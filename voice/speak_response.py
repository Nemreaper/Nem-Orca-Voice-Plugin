#!/usr/bin/env python3
"""Speak the last assistant response aloud via buffered edge-tts -> ffplay.

Supports Stop hooks from Claude Code, Antigravity (AGY in Orca), and Codex.

Modes:
  (no args)        Stop-hook mode. Reads hook JSON from stdin, extracts and
                   cleans the last assistant reply, and spawns a detached worker
                   to synthesize + play it. Never blocks, never raises (always
                   exits 0). Emits {"decision":""} on stdout for Antigravity hooks.
  --worker FILE    Worker mode. Reads prose from FILE, splits into sentence
                   groups, prefetches complete MP3 buffers with timeout/retry,
                   and plays each complete group via ffplay with zero mid-sentence
                   stalls. Runs detached from the hook.
  --stop           Immediately stops any currently playing readback and cancels
                   any active prefetch worker.

Runtime state, pidfiles, lockfile, and error log live in a per-user directory
outside the plugin (%LOCALAPPDATA%/NemVoice on Windows; macOS/Linux fallbacks;
overridable via NEM_VOICE_STATE_DIR).
"""

import datetime
import hashlib
import json
import os
import pathlib
import signal
import subprocess
import sys

sys.dont_write_bytecode = True

HERE = pathlib.Path(__file__).resolve().parent
_SCRIPT_PATH = str(pathlib.Path(__file__).resolve())
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import voice_playback as vp  # noqa: E402
import voice_runtime as vr  # noqa: E402
import voice_transcripts as vt  # noqa: E402

# Re-exported constants & public classes for callers and tests
DEFAULT_VOICE = vr.DEFAULT_VOICE
DEFAULT_RATE = vr.DEFAULT_RATE
RATE_RE = vr.RATE_RE
VOICE_ALIASES = vr.VOICE_ALIASES
DEFAULT_STATE = vr.DEFAULT_STATE
WORKER_ALLOWED_IMAGES = vr.WORKER_ALLOWED_IMAGES
PLAYER_ALLOWED_IMAGES = vr.PLAYER_ALLOWED_IMAGES

FIRST_GROUP_MAX_CHARS = vp.FIRST_GROUP_MAX_CHARS
NEXT_GROUP_MAX_CHARS = vp.NEXT_GROUP_MAX_CHARS
PREFETCH_AHEAD = vp.PREFETCH_AHEAD
PREFETCH_CONCURRENCY = vp.PREFETCH_CONCURRENCY
GROUP_FETCH_TIMEOUT_S = vp.GROUP_FETCH_TIMEOUT_S
GROUP_MAX_RETRIES = vp.GROUP_MAX_RETRIES
GROUP_RETRY_BACKOFF_S = vp.GROUP_RETRY_BACKOFF_S

DEDUP_TTL_S = vr.DEDUP_TTL_S
LOCK_TIMEOUT_S = vr.LOCK_TIMEOUT_S
LOCK_STALE_S = vr.LOCK_STALE_S
KILL_WAIT_TIMEOUT_S = vr.KILL_WAIT_TIMEOUT_S
ORPHAN_PAYLOAD_MAX_AGE_S = vr.ORPHAN_PAYLOAD_MAX_AGE_S
FFPLAY_MIN_TIMEOUT_S = vp.FFPLAY_MIN_TIMEOUT_S
FFPLAY_MAX_TIMEOUT_S = vp.FFPLAY_MAX_TIMEOUT_S

VoiceLockTimeoutError = vr.VoiceLockTimeoutError
VoicePaths = vr.VoicePaths
VoiceStateStore = vr.VoiceStateStore
ProcessController = vr.ProcessController
PlaybackSession = vp.PlaybackSession

# Pure helper re-exports
is_valid_rate = vr.is_valid_rate
sanitize_rate = vr.sanitize_rate
resolve_voice = vr.resolve_voice
short_voice_label = vr.short_voice_label
normalize_image_name = vr.normalize_image_name
resolve_state_dir = vr.resolve_state_dir
find_ffplay = vr.find_ffplay
get_session_key = vr.get_session_key
verify_process_identity = vr.verify_process_identity
get_process_info = vr.get_process_info

to_prose = vt.to_prose
split_into_groups = vt.split_into_groups
iter_jsonl_reverse = vt.iter_jsonl_reverse
extract_claude_turn = vt.extract_claude_turn
extract_agy_turn = vt.extract_agy_turn
extract_codex_turn = vt.extract_codex_turn
last_claude_text = vt.last_claude_text
last_claude_user_text = vt.last_claude_user_text
last_agy_text = vt.last_agy_text
last_agy_user_text = vt.last_agy_user_text
last_codex_text = vt.last_codex_text
last_codex_user_text = vt.last_codex_user_text
is_background_prompt = vt.is_background_prompt
is_background_run = vt.is_background_run

_is_zero_audio_error = vp.is_zero_audio_error
_compute_ffplay_timeout = vp.compute_ffplay_timeout
fetch_group_audio = vp.fetch_group_audio


def _is_windows():
    return vr.is_windows()


def resolve_effective_state_dir(script_dir=HERE, env=None, platform=None, home=None):
    return vr.resolve_effective_state_dir(
        script_dir=script_dir, env=env, platform=platform, home=home
    )


STATE_DIR = resolve_effective_state_dir()
STATE = STATE_DIR / ".voice-state"
LAST_HASH_FILE = STATE_DIR / ".voice-last-hash"
PIDFILE = STATE_DIR / ".voice-play.pid"
WORKER_PIDFILE = STATE_DIR / ".voice-worker.pid"
ERROR_LOG = STATE_DIR / ".voice-last-error.log"
LOCKFILE = STATE_DIR / ".voice.lock"


def configure_state_dir(path):
    """Redirect runtime state paths to a specific directory (primarily for legacy callers/tests)."""
    global STATE_DIR, STATE, LAST_HASH_FILE, PIDFILE, WORKER_PIDFILE, ERROR_LOG, LOCKFILE
    paths = VoicePaths.from_state_dir(path)
    STATE_DIR = paths.state_dir
    STATE = paths.state
    LAST_HASH_FILE = paths.last_hash
    PIDFILE = paths.pidfile
    WORKER_PIDFILE = paths.worker_pidfile
    ERROR_LOG = paths.error_log
    LOCKFILE = paths.lockfile
    return STATE_DIR


def _build_runtime():
    """Create a VoiceStateStore and ProcessController bound to the active STATE_DIR."""
    paths = VoicePaths.from_state_dir(STATE_DIR)

    def _query(pid):
        return vr.query_process_status(pid, info_fn=get_process_info)

    def _kill(pid):
        if os.name == "nt":
            try:
                proc = subprocess.run(
                    ["taskkill", "/F", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                    **vr.windows_hidden_subprocess_kwargs(),
                )
                return proc.returncode == 0
            except Exception:
                return False
        try:
            os.kill(pid, signal.SIGKILL)
            return True
        except ProcessLookupError:
            return False
        except Exception:
            return False

    store = VoiceStateStore(paths, query_status_fn=_query)
    if ERROR_LOG != paths.error_log:
        orig_write_error_log = store.write_error_log

        def _patched_write_error_log(entries):
            try:
                if not entries:
                    pathlib.Path(ERROR_LOG).unlink(missing_ok=True)
                    return
                lines = [json.dumps(e, ensure_ascii=False) for e in entries]
                vr.atomic_write_text(ERROR_LOG, "\n".join(lines) + "\n")
            except Exception:
                pass

        store.write_error_log = _patched_write_error_log
        _ = orig_write_error_log
    controller = ProcessController(store, query_fn=_query, kill_fn=_kill)
    return store, controller


def load_state_strict(retries=4, delay_s=0.025):
    store, _ = _build_runtime()
    return store.load_state_strict(retries=retries, delay_s=delay_s)


def load_state():
    store, _ = _build_runtime()
    return store.load_state()


def save_state(d):
    store, _ = _build_runtime()
    store.save_state(d)


def check_and_record_hash(
    prose_hash,
    session_key="default",
    now=None,
    ttl_s=DEDUP_TTL_S,
    timeout_s=LOCK_TIMEOUT_S,
):
    store, _ = _build_runtime()
    return store.check_and_record_hash(
        prose_hash, session_key=session_key, now=now, ttl_s=ttl_s, timeout_s=timeout_s
    )


def _voice_lock(timeout_s=LOCK_TIMEOUT_S, stale_s=LOCK_STALE_S):
    store, _ = _build_runtime()
    return store.voice_lock(timeout_s=timeout_s, stale_s=stale_s)


def query_process_status(pid):
    return vr.query_process_status(pid, info_fn=get_process_info)


def _read_pidfile(path):
    _, controller = _build_runtime()
    return controller.read_pidfile(path)


def _write_pidfile(path, pid, token="", image="", created_at=""):
    _, controller = _build_runtime()
    return controller.write_pidfile(path, pid, token=token, image=image, created_at=created_at)


def _kill_pidfile_detailed(path, allowed_images, skip_pid=None):
    _, controller = _build_runtime()
    return controller.kill_pidfile_detailed(path, allowed_images, skip_pid=skip_pid)


def _kill_pidfile(path, allowed_images, skip_pid=None):
    return _kill_pidfile_detailed(path, allowed_images, skip_pid=skip_pid)["status"] in (
        "stopped",
        "still_running",
    )


def stop_playback_detailed(skip_self=False, _locked=False, timeout_s=LOCK_TIMEOUT_S):
    _, controller = _build_runtime()
    return controller.stop_playback_detailed(
        skip_self=skip_self, _locked=_locked, timeout_s=timeout_s
    )


def stop_previous(skip_self=False, _locked=False, timeout_s=LOCK_TIMEOUT_S):
    _, controller = _build_runtime()
    return controller.stop_previous(skip_self=skip_self, _locked=_locked, timeout_s=timeout_s)


def sweep_orphan_payloads(state_dir=None, max_age_s=ORPHAN_PAYLOAD_MAX_AGE_S, now=None):
    paths = VoicePaths.from_state_dir(STATE_DIR if state_dir is None else state_dir)
    return VoiceStateStore(paths).sweep_orphan_payloads(max_age_s=max_age_s, now=now)


def _is_playback_enabled(allow_disabled=False):
    store, _ = _build_runtime()
    return store.is_playback_enabled(allow_disabled=allow_disabled)


def _play_buffer_sync(
    audio_bytes,
    ffplay,
    is_last=False,
    proc_holder=None,
    stop_event=None,
    *,
    worker_token=None,
    allow_disabled=False,
    wait_timeout_s=None,
):
    store, controller = _build_runtime()
    return vp.play_buffer_sync(
        audio_bytes,
        ffplay,
        store=store,
        controller=controller,
        is_last=is_last,
        proc_holder=proc_holder,
        stop_event=stop_event,
        worker_token=worker_token,
        allow_disabled=allow_disabled,
        wait_timeout_s=wait_timeout_s,
        popen_fn=subprocess.Popen,
    )


async def synthesize_and_play(
    prose,
    voice,
    rate,
    *,
    play_fn=None,
    communicate_factory=None,
    stop_event=None,
    first_max=FIRST_GROUP_MAX_CHARS,
    next_max=NEXT_GROUP_MAX_CHARS,
    prefetch_ahead=PREFETCH_AHEAD,
    prefetch_concurrency=PREFETCH_CONCURRENCY,
    timeout_s=GROUP_FETCH_TIMEOUT_S,
    max_retries=GROUP_MAX_RETRIES,
    backoff_s=GROUP_RETRY_BACKOFF_S,
    write_error_log=True,
    fallback_voice=DEFAULT_VOICE,
):
    store, _ = _build_runtime()
    return await vp.synthesize_and_play(
        prose,
        voice,
        rate,
        play_fn=play_fn,
        communicate_factory=communicate_factory,
        stop_event=stop_event,
        first_max=first_max,
        next_max=next_max,
        prefetch_ahead=prefetch_ahead,
        prefetch_concurrency=prefetch_concurrency,
        timeout_s=timeout_s,
        max_retries=max_retries,
        backoff_s=backoff_s,
        write_error_log=write_error_log,
        store=store,
        fallback_voice=fallback_voice,
    )


def spawn_worker(prose, voice=None, rate=None, *, store=None):
    """Spawn a detached --worker subprocess with -B, storing transient payload in state_dir."""
    active_store = store if store is not None else _build_runtime()[0]
    tmp_path = None
    try:
        tmp_path = active_store.create_payload_file(prose)
    except Exception:
        return False

    exe = sys.executable
    if _is_windows():
        pyw = pathlib.Path(exe).with_name("pythonw.exe")
        if pyw.exists():
            exe = str(pyw)

    cmd = [exe, "-B", _SCRIPT_PATH, "--worker", tmp_path]
    if voice:
        cmd.extend(["--voice", resolve_voice(voice)])
    if rate:
        cmd.extend(["--rate", sanitize_rate(rate)])

    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["NEM_VOICE_STATE_DIR"] = str(active_store.paths.state_dir)

    popen_kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "env": env,
    }
    if _is_windows():
        popen_kwargs.update(
            vr.windows_hidden_subprocess_kwargs(
                extra_creationflags=vr.CREATE_NEW_PROCESS_GROUP
            )
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        subprocess.Popen(cmd, **popen_kwargs)
        return True
    except Exception:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
        return False


def hook_mode(store=None):
    raw_in = ""
    try:
        raw_in = sys.stdin.read()
        data = json.loads(raw_in) if raw_in.strip() else {}
    except Exception:
        data = {}

    is_agy = (
        "transcriptPath" in data
        or "hookEventName" in data
        or "terminationReason" in data
        or "conversationId" in data
    )

    active_store = store if store is not None else _build_runtime()[0]

    try:
        state, _exists = active_store.load_state_strict()
        if state is None or not state.get("enabled", True):
            return

        if is_agy:
            reason = str(data.get("terminationReason") or "")
            if reason and reason not in ("NO_TOOL_CALL", "TERMINAL_STEP_TYPE"):
                return

        raw_text, user_text = vt.extract_transcript_turn(data, is_agy=is_agy)
        if state.get("mute_background", True) and is_background_run(
            data, preextracted_user=user_text
        ):
            return

        stripped = raw_text.strip()
        if not stripped or stripped == "NO_REPLY" or stripped.startswith("NO_REPLY\n"):
            return

        prose = to_prose(stripped)
        if len(prose) < 2:
            return

        h = hashlib.sha1(prose.encode("utf-8")).hexdigest()
        session_key = get_session_key(data)
        try:
            if active_store.check_and_record_hash(h, session_key=session_key):
                return
        except VoiceLockTimeoutError:
            return

        spawn_worker(
            prose,
            voice=resolve_voice(state.get("voice") or DEFAULT_VOICE),
            rate=sanitize_rate(state.get("rate") or DEFAULT_RATE),
        )
    finally:
        if is_agy:
            try:
                sys.stdout.write('{"decision":""}\n')
                sys.stdout.flush()
            except Exception:
                pass


def run_foreground_test(
    prose,
    voice=None,
    rate=None,
    *,
    ffplay=None,
    communicate_factory=None,
    play_fn=None,
    store=None,
    controller=None,
):
    """Verify edge_tts import, synthesize, and play a test line in the foreground."""
    if store is None or controller is None:
        default_store, default_controller = _build_runtime()
        store = store or default_store
        controller = controller or default_controller

    ffp = ffplay if ffplay is not None else find_ffplay()
    if not ffp:
        msg = (
            "ERROR: ffplay not found on PATH or in WinGet FFmpeg packages. "
            "Install FFmpeg to play audio."
        )
        print(msg, file=sys.stderr)
        store.write_error_log(
            [
                {
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "error": msg,
                }
            ]
        )
        return 1, msg

    if communicate_factory is None:
        edge_tts_mod, err = vp.import_edge_tts(store)
        if edge_tts_mod is None:
            return 1, err
        communicate_factory = edge_tts_mod.Communicate

    state = store.load_state()
    use_voice = resolve_voice(voice or state.get("voice") or DEFAULT_VOICE)
    use_rate = sanitize_rate(rate or state.get("rate") or DEFAULT_RATE)

    session = PlaybackSession(
        store,
        controller,
        allow_disabled=True,
        ffplay=ffp,
        communicate_factory=communicate_factory,
        play_fn=play_fn,
        popen_fn=subprocess.Popen,
    )
    try:
        session.claim_worker()
        summary = session.run(prose, use_voice, use_rate)
    except Exception as exc:
        msg = f"ERROR: {type(exc).__name__}: {exc}"
        print(msg, file=sys.stderr)
        store.write_error_log(
            [
                {
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "voice": use_voice,
                    "rate": use_rate,
                    "error": msg,
                }
            ]
        )
        return 1, msg
    finally:
        session.release()

    if summary["groups_played"] == 0:
        err_detail = (
            summary["errors"][0].get("error")
            if summary.get("errors")
            else "No audio could be synthesized or played"
        )
        msg = f"ERROR: {err_detail}"
        print(msg, file=sys.stderr)
        return 1, msg

    final_voice = summary.get("voice_used") or use_voice
    return 0, f"Playing test line with {final_voice} @ {use_rate} via {ffp}"


def worker_mode(
    textfile,
    voice=None,
    rate=None,
    *,
    allow_disabled=False,
    communicate_factory=None,
    store=None,
    controller=None,
):
    try:
        prose = pathlib.Path(textfile).read_text(encoding="utf-8")
    except Exception:
        prose = ""
    finally:
        try:
            os.unlink(textfile)
        except Exception:
            pass
    if not prose.strip():
        return 0

    if store is None or controller is None:
        default_store, default_controller = _build_runtime()
        store = store or default_store
        controller = controller or default_controller

    session = PlaybackSession(
        store,
        controller,
        allow_disabled=allow_disabled,
        communicate_factory=communicate_factory,
        popen_fn=subprocess.Popen,
    )
    try:
        if not session.claim_worker():
            return 0

        ffplay = find_ffplay()
        if not ffplay:
            msg = (
                "ERROR: ffplay not found on PATH or in WinGet FFmpeg packages. "
                "Install FFmpeg to play audio."
            )
            print(msg, file=sys.stderr)
            store.write_error_log(
                [
                    {
                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "error": msg,
                    }
                ]
            )
            return 1
        session.ffplay = ffplay

        if session.communicate_factory is None:
            edge_tts_mod, _err = vp.import_edge_tts(store)
            if edge_tts_mod is None:
                return 1
            session.communicate_factory = edge_tts_mod.Communicate

        state, _exists = store.load_state_strict()
        if state is None:
            if not allow_disabled:
                return 0
            state = dict(DEFAULT_STATE)
        if not allow_disabled and not state.get("enabled", True):
            return 0

        use_voice = resolve_voice(voice or state.get("voice") or DEFAULT_VOICE)
        use_rate = sanitize_rate(rate or state.get("rate") or DEFAULT_RATE)

        try:
            summary = session.run(prose, use_voice, use_rate)
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            print(f"ERROR: {msg}", file=sys.stderr)
            store.write_error_log(
                [
                    {
                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "voice": use_voice,
                        "rate": use_rate,
                        "error": msg,
                    }
                ]
            )
            return 1

        if summary["groups_played"] == 0 and not summary["stopped"] and summary["errors"]:
            err = summary["errors"][0].get("error", "UnknownError")
            print(f"ERROR: {err}", file=sys.stderr)
            return 1
        return 0
    except VoiceLockTimeoutError as exc:
        msg = f"VoiceLockTimeoutError: {exc}"
        print(f"ERROR: {msg}", file=sys.stderr)
        store.write_error_log(
            [
                {
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "error": msg,
                }
            ]
        )
        return 1
    finally:
        session.release()


def main():
    args = sys.argv[1:]
    if len(args) >= 2 and args[0] == "--worker":
        voice = None
        rate = None
        if "--voice" in args:
            i = args.index("--voice")
            if i + 1 < len(args):
                voice = args[i + 1]
        if "--rate" in args:
            i = args.index("--rate")
            if i + 1 < len(args):
                rate = args[i + 1]
        try:
            rc = worker_mode(args[1], voice=voice, rate=rate)
        except Exception as exc:
            print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
            rc = 1
        sys.exit(rc)
    try:
        if "--stop" in args:
            stop_previous()
        else:
            hook_mode()
    except Exception:
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
