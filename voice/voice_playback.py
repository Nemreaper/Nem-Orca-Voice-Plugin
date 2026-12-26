#!/usr/bin/env python3
"""Global-free buffered edge-tts synthesis, communicate-safe ffplay runner, and PlaybackSession."""

import asyncio
import datetime
import inspect
import os
import signal
import subprocess
import sys
import threading
import time
import uuid

sys.dont_write_bytecode = True

import voice_runtime as vr  # noqa: E402
import voice_transcripts as vt  # noqa: E402

# Sentence-group buffering & prefetch tuning
FIRST_GROUP_MAX_CHARS = vt.FIRST_GROUP_MAX_CHARS
NEXT_GROUP_MAX_CHARS = vt.NEXT_GROUP_MAX_CHARS
PREFETCH_AHEAD = 2
PREFETCH_CONCURRENCY = 1
CHUNK_IDLE_TIMEOUT_S = 10.0
GROUP_FETCH_TIMEOUT_S = 20.0
GROUP_MAX_RETRIES = 2
GROUP_RETRY_BACKOFF_S = 0.6

FFPLAY_MIN_TIMEOUT_S = 30.0
FFPLAY_MAX_TIMEOUT_S = 120.0

_ZERO_AUDIO_EXC_NAMES = frozenset({"NoAudioReceived", "ConnectionClosedBeforeAudio"})


def is_zero_audio_error(exc):
    mro_names = {cls.__name__ for cls in type(exc).__mro__}
    if mro_names & _ZERO_AUDIO_EXC_NAMES:
        return True
    msg = str(exc)
    return (
        "NoAudioReceived" in msg
        or "ConnectionClosedBeforeAudio" in msg
        or "EmptyAudio" in msg
        or "No audio was received" in msg
    )


def compute_ffplay_timeout(audio_bytes):
    """Compute a bounded playback timeout for a single audio buffer."""
    estimated = (len(audio_bytes) / 4000.0) + 15.0
    return max(FFPLAY_MIN_TIMEOUT_S, min(FFPLAY_MAX_TIMEOUT_S, estimated))


def import_edge_tts(store=None):
    """Import edge_tts and log actionable error on failure."""
    try:
        import edge_tts

        return edge_tts, None
    except Exception as exc:
        msg = (
            f"ERROR: edge_tts import failed ({type(exc).__name__}: {exc}). "
            "Install with: pip install edge-tts"
        )
        print(msg, file=sys.stderr)
        if store is not None:
            store.write_error_log(
                [
                    {
                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "error": msg,
                    }
                ]
            )
        return None, msg


def _factory_accepts_max_retries(factory):
    """Return True if communicate_factory accepts a max_retries keyword argument."""
    try:
        sig = inspect.signature(factory)
    except (TypeError, ValueError):
        return False
    params = sig.parameters
    if "max_retries" in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


async def fetch_group_audio(
    text,
    voice,
    rate,
    *,
    group_index=0,
    timeout_s=GROUP_FETCH_TIMEOUT_S,
    chunk_idle_timeout_s=CHUNK_IDLE_TIMEOUT_S,
    max_retries=GROUP_MAX_RETRIES,
    backoff_s=GROUP_RETRY_BACKOFF_S,
    communicate_factory=None,
    stop_event=None,
    fallback_voice=vr.DEFAULT_VOICE,
):
    """Fetch 100% of a sentence group's MP3 bytes with per-chunk idle timeout,
    overall timeout cap, bounded retries, and automatic fallback to DEFAULT_VOICE
    when a non-default voice yields zero audio.
    """
    if communicate_factory is None:
        import edge_tts

        communicate_factory = edge_tts.Communicate

    safe_rate = vr.sanitize_rate(rate)
    t_start = time.perf_counter()
    disable_inner_retries = _factory_accepts_max_retries(communicate_factory)
    effective_idle_s = chunk_idle_timeout_s
    if effective_idle_s is not None and timeout_s is not None:
        effective_idle_s = min(float(effective_idle_s), float(timeout_s))

    async def _attempt_voice(target_voice):
        last_err = None
        saw_zero_audio = False
        attempts = 0
        total_attempts = max(1, int(max_retries) + 1)

        for attempt in range(1, total_attempts + 1):
            if stop_event is not None and stop_event.is_set():
                raise asyncio.CancelledError()
            attempts = attempt
            try:

                async def _collect():
                    buf = bytearray()
                    if disable_inner_retries:
                        comm = communicate_factory(
                            text, target_voice, rate=safe_rate, max_retries=0
                        )
                    else:
                        comm = communicate_factory(text, target_voice, rate=safe_rate)
                    aiter = comm.stream().__aiter__()
                    try:
                        while True:
                            if stop_event is not None and stop_event.is_set():
                                raise asyncio.CancelledError()
                            try:
                                if effective_idle_s is not None and effective_idle_s > 0:
                                    chunk = await asyncio.wait_for(
                                        aiter.__anext__(), timeout=effective_idle_s
                                    )
                                else:
                                    chunk = await aiter.__anext__()
                            except StopAsyncIteration:
                                break
                            if stop_event is not None and stop_event.is_set():
                                raise asyncio.CancelledError()
                            if chunk.get("type") == "audio":
                                data = chunk.get("data")
                                if data:
                                    buf.extend(data)
                    finally:
                        aclose = getattr(aiter, "aclose", None)
                        if callable(aclose):
                            try:
                                await aclose()
                            except Exception:
                                pass
                    if not buf:
                        raise ValueError("EmptyAudio: no audio bytes received")
                    return bytes(buf)

                audio = await asyncio.wait_for(_collect(), timeout=timeout_s)
                return audio, attempts, None, False
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                err_name = type(exc).__name__
                err_msg = str(exc) or err_name
                last_err = f"{err_name}: {err_msg}"
                if is_zero_audio_error(exc):
                    saw_zero_audio = True
                if attempt < total_attempts:
                    wait_s = backoff_s * attempt
                    if wait_s > 0:
                        await asyncio.sleep(wait_s)

        return None, attempts, last_err or "UnknownError", saw_zero_audio

    audio, attempts, last_err, saw_zero_audio = await _attempt_voice(voice)
    if audio is not None:
        return audio, {
            "group_index": group_index,
            "voice": voice,
            "chars": len(text),
            "bytes": len(audio),
            "attempts": attempts,
            "retries": attempts - 1,
            "elapsed_s": round(time.perf_counter() - t_start, 3),
            "ok": True,
            "error": None,
            "fallback_used": False,
        }

    if saw_zero_audio and fallback_voice and voice != fallback_voice:
        fb_audio, fb_attempts, fb_err, _ = await _attempt_voice(fallback_voice)
        total_attempts = attempts + fb_attempts
        if fb_audio is not None:
            return fb_audio, {
                "group_index": group_index,
                "voice": fallback_voice,
                "original_voice": voice,
                "chars": len(text),
                "bytes": len(fb_audio),
                "attempts": total_attempts,
                "retries": total_attempts - 1,
                "elapsed_s": round(time.perf_counter() - t_start, 3),
                "ok": True,
                "error": None,
                "fallback_used": True,
            }
        last_err = f"{last_err}; fallback {fallback_voice} failed: {fb_err}"
        attempts = total_attempts

    return None, {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "group_index": group_index,
        "voice": voice,
        "rate": safe_rate,
        "chars": len(text),
        "bytes": 0,
        "attempts": attempts,
        "retries": max(0, attempts - 1),
        "elapsed_s": round(time.perf_counter() - t_start, 3),
        "ok": False,
        "error": last_err or "UnknownError",
        "fallback_used": False,
    }


def play_buffer_sync(
    audio_bytes,
    ffplay,
    *,
    store,
    controller,
    is_last=False,
    proc_holder=None,
    stop_event=None,
    worker_token=None,
    allow_disabled=False,
    wait_timeout_s=None,
    popen_fn=None,
):
    """Play a complete MP3 byte buffer via ffplay using communicate() with bounded timeout."""
    if stop_event is not None and stop_event.is_set():
        return False

    pad = "0.5" if is_last else "0.05"
    popen_kwargs = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        **vr.windows_hidden_subprocess_kwargs(),
    }

    launcher = subprocess.Popen if popen_fn is None else popen_fn

    try:
        with store.voice_lock():
            if stop_event is not None and stop_event.is_set():
                return False
            if worker_token is not None and not controller.worker_still_owns_pidfile(worker_token):
                return False
            if not store.is_playback_enabled(allow_disabled=allow_disabled):
                return False

            try:
                proc = launcher(
                    [
                        ffplay,
                        "-nodisp",
                        "-autoexit",
                        "-loglevel",
                        "quiet",
                        "-af",
                        f"apad=pad_dur={pad}",
                        "-i",
                        "pipe:0",
                    ],
                    **popen_kwargs,
                )
            except Exception as exc:
                msg = f"ERROR: failed to launch ffplay ({ffplay}): {exc}"
                print(msg, file=sys.stderr)
                store.write_error_log(
                    [
                        {
                            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            "error": msg,
                        }
                    ]
                )
                return False

            if proc_holder is not None:
                proc_holder["proc"] = proc
            controller.write_pidfile(
                store.paths.pidfile, proc.pid, token=worker_token or "", image="ffplay"
            )
    except vr.VoiceLockTimeoutError as exc:
        store.write_error_log(
            [
                {
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "error": f"VoiceLockTimeoutError: {exc}",
                }
            ]
        )
        return False

    timeout = (
        float(wait_timeout_s)
        if wait_timeout_s is not None
        else compute_ffplay_timeout(audio_bytes)
    )
    timed_out = False
    rc = 1

    def _feed_stdin():
        if proc.stdin is None:
            return
        try:
            proc.stdin.write(audio_bytes)
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    writer_thread = None
    try:
        if proc.stdin is not None:
            writer_thread = threading.Thread(target=_feed_stdin, daemon=True)
            writer_thread.start()
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            store.write_error_log(
                [
                    {
                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "error": f"TimeoutError: ffplay exceeded {timeout:.1f}s wait timeout",
                    }
                ]
            )
    finally:
        if writer_thread is not None:
            writer_thread.join(timeout=1.0)
        if proc_holder is not None and proc_holder.get("proc") is proc:
            proc_holder["proc"] = None
        try:
            with store.voice_lock():
                rec = controller.read_pidfile(store.paths.pidfile)
                if rec is not None and rec.get("pid") == proc.pid:
                    try:
                        store.paths.pidfile.unlink(missing_ok=True)
                    except Exception:
                        pass
        except vr.VoiceLockTimeoutError:
            pass

    if timed_out:
        return False
    if stop_event is not None and stop_event.is_set():
        return False
    if rc != 0:
        return False
    return True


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
    chunk_idle_timeout_s=CHUNK_IDLE_TIMEOUT_S,
    max_retries=GROUP_MAX_RETRIES,
    backoff_s=GROUP_RETRY_BACKOFF_S,
    write_error_log=True,
    store=None,
    fallback_voice=vr.DEFAULT_VOICE,
):
    """Split prose into sentence groups, prefetch ahead into full buffers, and play."""
    groups = vt.split_into_groups(prose, first_max=first_max, next_max=next_max)
    safe_rate = vr.sanitize_rate(rate)
    active_voice = vr.resolve_voice(voice)
    if not groups:
        return {
            "groups_total": 0,
            "groups_played": 0,
            "groups_skipped": 0,
            "retries": 0,
            "stopped": False,
            "first_sound_s": None,
            "inter_group_pauses_s": [],
            "errors": [],
            "fallback_used": False,
            "voice_used": active_voice,
        }

    if stop_event is None:
        stop_event = asyncio.Event()

    sem = asyncio.Semaphore(max(1, int(prefetch_concurrency)))
    tasks = {}

    async def _bounded_fetch(idx, text, target_voice):
        async with sem:
            if stop_event.is_set():
                raise asyncio.CancelledError()
            return await fetch_group_audio(
                text,
                target_voice,
                safe_rate,
                group_index=idx,
                timeout_s=timeout_s,
                chunk_idle_timeout_s=chunk_idle_timeout_s,
                max_retries=max_retries,
                backoff_s=backoff_s,
                communicate_factory=communicate_factory,
                stop_event=stop_event,
                fallback_voice=fallback_voice,
            )

    def _ensure_scheduled(start_idx, end_idx):
        for j in range(start_idx, min(len(groups), end_idx)):
            if j not in tasks and not stop_event.is_set():
                tasks[j] = asyncio.create_task(_bounded_fetch(j, groups[j], active_voice))

    t0 = time.perf_counter()
    first_sound_s = None
    last_play_end_t = None
    inter_group_pauses = []
    groups_played = 0
    groups_skipped = 0
    total_retries = 0
    errors = []
    stopped = False
    fallback_used = False

    try:
        for idx in range(len(groups)):
            if stop_event.is_set():
                stopped = True
                break
            _ensure_scheduled(idx, idx + 1)
            try:
                audio, meta = await tasks[idx]
            except asyncio.CancelledError:
                stopped = True
                break

            total_retries += meta.get("retries", 0)
            if meta.get("fallback_used"):
                fallback_used = True
                active_voice = meta.get("voice") or fallback_voice or vr.DEFAULT_VOICE

            if audio is None:
                groups_skipped += 1
                errors.append(meta)
                continue

            if stop_event.is_set():
                stopped = True
                break

            # Prefetch Group N+1 only after Group N finishes synthesizing and enters playback.
            _ensure_scheduled(idx + 1, idx + 1 + max(1, int(prefetch_ahead)))

            now = time.perf_counter()
            if first_sound_s is None:
                first_sound_s = round(now - t0, 3)
            elif last_play_end_t is not None:
                inter_group_pauses.append(round(max(0.0, now - last_play_end_t), 3))

            if play_fn is not None:
                ok = await play_fn(audio, idx, idx == len(groups) - 1)
                if ok is False:
                    stop_event.set()
                    stopped = True
                    break

            last_play_end_t = time.perf_counter()
            groups_played += 1
    finally:
        pending = [t for t in tasks.values() if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    if write_error_log and store is not None:
        if errors:
            store.write_error_log(errors)
        elif not stopped and groups_played > 0:
            store.write_error_log([])

    return {
        "groups_total": len(groups),
        "groups_played": groups_played,
        "groups_skipped": groups_skipped,
        "retries": total_retries,
        "stopped": stopped,
        "first_sound_s": first_sound_s,
        "inter_group_pauses_s": inter_group_pauses,
        "total_s": round(time.perf_counter() - t0, 3),
        "errors": errors,
        "fallback_used": fallback_used,
        "voice_used": active_voice,
    }


class PlaybackSession:
    """Unified playback lifecycle shared by worker_mode, run_foreground_test, and voice_sample."""

    def __init__(
        self,
        store,
        controller,
        *,
        allow_disabled=False,
        ffplay=None,
        communicate_factory=None,
        play_fn=None,
        popen_fn=None,
        wait_timeout_s=None,
    ):
        self.store = store
        self.controller = controller
        self.allow_disabled = bool(allow_disabled)
        self.ffplay = ffplay
        self.communicate_factory = communicate_factory
        self.play_fn = play_fn
        self.popen_fn = popen_fn
        self.wait_timeout_s = wait_timeout_s
        self.token = uuid.uuid4().hex
        self.proc_holder = {"proc": None}
        self._claimed = False

    def claim_worker(self):
        """Claim worker_pidfile under exclusive lock before heavy imports."""
        with self.store.voice_lock():
            if not self.store.is_playback_enabled(allow_disabled=self.allow_disabled):
                return False
            self.controller.stop_previous(skip_self=True, _locked=True)
            self.controller.write_pidfile(
                self.store.paths.worker_pidfile, os.getpid(), token=self.token
            )
            self._claimed = True
            return True

    def release(self):
        proc = self.proc_holder.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        if self._claimed:
            try:
                with self.store.voice_lock():
                    if self.controller.worker_still_owns_pidfile(self.token):
                        try:
                            self.store.paths.worker_pidfile.unlink(missing_ok=True)
                        except Exception:
                            pass
            except vr.VoiceLockTimeoutError:
                pass
            self._claimed = False

    async def run_async(self, prose, voice, rate, *, write_error_log=True):
        """Synthesize and play prose inside an active asyncio event loop with signal handling."""
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()
        previous_handlers = {}
        proc_holder = self.proc_holder

        def _request_stop(*_args):
            try:
                loop.call_soon_threadsafe(stop_event.set)
            except RuntimeError:
                pass
            proc = proc_holder.get("proc")
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                previous_handlers[sig] = signal.signal(sig, _request_stop)
            except Exception:
                pass

        async def _default_play(audio_bytes, _idx, is_last):
            if stop_event.is_set():
                return False
            if self._claimed and not self.controller.worker_still_owns_pidfile(self.token):
                stop_event.set()
                return False
            if not self.store.is_playback_enabled(allow_disabled=self.allow_disabled):
                stop_event.set()
                return False
            ok = await asyncio.to_thread(
                play_buffer_sync,
                audio_bytes,
                self.ffplay,
                store=self.store,
                controller=self.controller,
                is_last=is_last,
                proc_holder=proc_holder,
                stop_event=stop_event,
                worker_token=self.token if self._claimed else None,
                allow_disabled=self.allow_disabled,
                wait_timeout_s=self.wait_timeout_s,
                popen_fn=self.popen_fn,
            )
            if not ok or (
                self._claimed and not self.controller.worker_still_owns_pidfile(self.token)
            ):
                stop_event.set()
                return False
            return True

        try:
            return await synthesize_and_play(
                prose,
                voice,
                rate,
                play_fn=self.play_fn or _default_play,
                communicate_factory=self.communicate_factory,
                stop_event=stop_event,
                write_error_log=write_error_log,
                store=self.store,
            )
        finally:
            for sig, prev in previous_handlers.items():
                try:
                    signal.signal(sig, prev)
                except Exception:
                    pass

    def run(self, prose, voice, rate, *, write_error_log=True):
        """Synchronous wrapper running run_async in a fresh event loop."""
        return asyncio.run(
            self.run_async(prose, voice, rate, write_error_log=write_error_log)
        )
