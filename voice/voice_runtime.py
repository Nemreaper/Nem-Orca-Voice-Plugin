#!/usr/bin/env python3
"""Global-free runtime paths, state store, lock, and process control for Nem Voice."""

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import glob
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

sys.dont_write_bytecode = True

DEFAULT_VOICE = "en-US-AndrewNeural"
DEFAULT_RATE = "-5%"
RATE_RE = re.compile(r"^[+-]\d+%$")

# Deduplication, locking, payload sweep, and process wait bounds
DEDUP_TTL_S = 30.0
LOCK_TIMEOUT_S = 3.0
LOCK_STALE_S = 10.0
KILL_WAIT_TIMEOUT_S = 2.0
ORPHAN_PAYLOAD_MAX_AGE_S = 300.0

# Replaced/deprecated edge-tts voice IDs mapped to active Neural equivalents.
# en-US-AndrewNeural is passed verbatim. Any voice that returns zero audio
# also falls back automatically to DEFAULT_VOICE at synthesis time.
VOICE_ALIASES = {
    "en-GB-RyanNeural": "en-GB-ThomasNeural",
    "en-GB-SoniaNeural": "en-GB-LibbyNeural",
}

DEFAULT_STATE = {
    "enabled": True,
    "voice": DEFAULT_VOICE,
    "rate": DEFAULT_RATE,
    "mute_background": True,
}

WORKER_ALLOWED_IMAGES = frozenset({"python", "pythonw", "python3", "py"})
PLAYER_ALLOWED_IMAGES = frozenset({"ffplay"})


class VoiceLockTimeoutError(TimeoutError):
    """Raised when the cross-process voice lock cannot be acquired within timeout."""


def is_windows():
    return os.name == "nt"


CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
STARTF_USESHOWWINDOW = 0x00000001
SW_HIDE = 0


def windows_hidden_subprocess_kwargs(*, extra_creationflags=0):
    """Return Windows subprocess kwargs that suppress console windows on nt; {} elsewhere."""
    if not is_windows():
        return {}
    kwargs = {
        "creationflags": CREATE_NO_WINDOW | int(extra_creationflags),
    }
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_cls is not None:
        startupinfo = startupinfo_cls()
        startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", STARTF_USESHOWWINDOW)
        startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", SW_HIDE)
        kwargs["startupinfo"] = startupinfo
    return kwargs


def is_valid_rate(rate):
    """Return True if rate matches ^[+-]\\d+%$ (e.g. -5%, +0%, +15%)."""
    return isinstance(rate, str) and bool(RATE_RE.fullmatch(rate.strip()))


def sanitize_rate(rate, default=DEFAULT_RATE):
    """Return a validated rate string, or default if invalid."""
    if is_valid_rate(rate):
        return rate.strip()
    return default


def resolve_voice(voice):
    """Resolve voice aliases and fallback to DEFAULT_VOICE if empty."""
    raw = voice.strip() if isinstance(voice, str) else ""
    if not raw:
        return DEFAULT_VOICE
    return VOICE_ALIASES.get(raw, raw)


def short_voice_label(voice):
    """Return the concise spoken/display voice name (e.g. en-US-AndrewNeural -> Andrew)."""
    resolved = resolve_voice(voice)
    last = resolved.split("-")[-1]
    for suffix in ("MultilingualNeural", "Neural"):
        if last.endswith(suffix):
            last = last[: -len(suffix)]
            break
    return last or "Voice"


def normalize_image_name(name):
    """Normalize a process image path/name for cross-tool comparison."""
    if not isinstance(name, str) or not name.strip():
        return ""
    base = name.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def expand_home_path(raw_path, home_dir=None):
    """Expand a leading '~' or '~/' / '~\\' identically to src/worker.ts."""
    trimmed = str(raw_path or "").strip()
    base_home = pathlib.Path.home() if home_dir is None else pathlib.Path(home_dir)
    if trimmed == "~":
        return base_home
    if trimmed.startswith("~/") or trimmed.startswith("~\\"):
        return base_home / trimmed[2:]
    return pathlib.Path(trimmed)


def _read_nem_voice_manifest(manifest_path):
    """Return parsed manifest dict iff manifest_path is a valid nem-voice orca-plugin.json."""
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if isinstance(data, dict) and data.get("id") == "nem-voice":
        return data
    return None


def is_bundled_plugin_dir(script_dir):
    """Return True iff script_dir is a bundled Nem Voice plugin directory.

    Matches:
    - A Nem Voice plugin root itself (contains orca-plugin.json with id == 'nem-voice').
    - The bundled 'voice' folder inside a Nem Voice plugin root (parent has
      orca-plugin.json with id == 'nem-voice' and its declared main entry exists).

    External folders whose parent merely happens to contain an unrelated orca-plugin.json
    return False so state stays beside those external scripts.
    """
    base = pathlib.Path(script_dir).resolve()
    if _read_nem_voice_manifest(base / "orca-plugin.json") is not None:
        return True
    if base.name.lower() == "voice":
        parent = base.parent
        manifest = _read_nem_voice_manifest(parent / "orca-plugin.json")
        if manifest is not None:
            main_rel = manifest.get("main")
            if isinstance(main_rel, str) and main_rel.strip() and (parent / main_rel).is_file():
                return True
    return False


def resolve_state_dir(env=None, platform=None, home=None):
    """Resolve the per-user runtime state directory identically to src/worker.ts."""
    env_map = os.environ if env is None else env
    plat = sys.platform if platform is None else platform
    home_dir = pathlib.Path.home() if home is None else pathlib.Path(home)

    override = str(env_map.get("NEM_VOICE_STATE_DIR", "") or "").strip()
    if override:
        return expand_home_path(override, home_dir=home_dir)

    if plat == "win32":
        local_app = str(env_map.get("LOCALAPPDATA", "") or "").strip()
        if local_app:
            return pathlib.Path(local_app) / "NemVoice"
        return home_dir / "AppData" / "Local" / "NemVoice"

    if plat == "darwin":
        return home_dir / "Library" / "Application Support" / "NemVoice"

    xdg_state = str(env_map.get("XDG_STATE_HOME", "") or "").strip()
    if xdg_state:
        return pathlib.Path(xdg_state) / "NemVoice"
    return home_dir / ".local" / "state" / "NemVoice"


def resolve_effective_state_dir(script_dir, env=None, platform=None, home=None):
    """Resolve runtime state directory with locked precedence:

    1. NEM_VOICE_STATE_DIR always wins (even over an external scripts folder), with '~' expanded.
    2. Bundled scripts inside a Nem Voice plugin bundle use per-user state dir.
    3. External standalone scripts folders keep state beside those scripts.
    """
    env_map = os.environ if env is None else env
    home_dir = pathlib.Path.home() if home is None else pathlib.Path(home)
    override = str(env_map.get("NEM_VOICE_STATE_DIR", "") or "").strip()
    if override:
        return expand_home_path(override, home_dir=home_dir)

    base = pathlib.Path(script_dir).resolve()
    if is_bundled_plugin_dir(base):
        return resolve_state_dir(env=env_map, platform=platform, home=home_dir)
    return base


def find_ffplay():
    """Locate ffplay dynamically so WinGet FFmpeg upgrades never break TTS."""
    found = shutil.which("ffplay")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        link = pathlib.Path(local_app) / "Microsoft" / "WinGet" / "Links" / "ffplay.exe"
        if link.is_file():
            return str(link)
        pattern = str(
            pathlib.Path(local_app)
            / "Microsoft"
            / "WinGet"
            / "Packages"
            / "Gyan.FFmpeg*"
            / "*"
            / "bin"
            / "ffplay.exe"
        )
        matches = sorted(glob.glob(pattern), reverse=True)
        if matches:
            return matches[0]
    return ""


def atomic_write_text(path, content):
    """Atomically write text using a unique temp filename in the target directory."""
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def read_json_retry(path, retries=4, delay_s=0.025):
    """Read and parse a JSON object from path with brief retries for concurrent replace races.

    Returns (dict | None, exists_on_disk: bool).
    """
    target = pathlib.Path(path)
    if not target.exists():
        return None, False
    for attempt in range(max(1, int(retries))):
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw, True
        except FileNotFoundError:
            return None, False
        except Exception:
            pass
        if attempt + 1 < retries:
            time.sleep(delay_s)
    return None, target.exists()


def merge_state(raw):
    merged = dict(DEFAULT_STATE)
    if isinstance(raw, dict):
        if isinstance(raw.get("enabled"), bool):
            merged["enabled"] = raw["enabled"]
        if isinstance(raw.get("voice"), str) and raw["voice"].strip():
            merged["voice"] = resolve_voice(raw["voice"])
        if isinstance(raw.get("rate"), str) and is_valid_rate(raw["rate"]):
            merged["rate"] = raw["rate"].strip()
        if isinstance(raw.get("mute_background"), bool):
            merged["mute_background"] = raw["mute_background"]
    return merged


def get_session_key(data):
    """Derive a stable per-session deduplication key from hook payload."""
    if isinstance(data, dict):
        for key in (
            "conversationId",
            "session_id",
            "sessionId",
            "transcriptPath",
            "transcript_path",
        ):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return "default"


def _unlink_with_retry(path, attempts=30, delay_s=0.02):
    target = pathlib.Path(path)
    for i in range(max(1, attempts)):
        try:
            target.unlink(missing_ok=True)
            return True
        except PermissionError:
            if i + 1 < attempts:
                time.sleep(delay_s)
        except Exception:
            return False
    return False


def _get_process_info_win32(pid):
    try:
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        ERROR_INVALID_PARAMETER = 87
        STILL_ACTIVE = 259
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL

        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            if err == ERROR_INVALID_PARAMETER:
                return None
            return {"_indeterminate": True, "reason": f"OpenProcess error {err}"}
        try:
            exit_code = wintypes.DWORD(0)
            if k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                if exit_code.value != STILL_ACTIVE:
                    return None

            c_t = wintypes.FILETIME()
            e_t = wintypes.FILETIME()
            k_t = wintypes.FILETIME()
            u_t = wintypes.FILETIME()
            created_at = ""
            if k32.GetProcessTimes(
                handle,
                ctypes.byref(c_t),
                ctypes.byref(e_t),
                ctypes.byref(k_t),
                ctypes.byref(u_t),
            ):
                created_at = str((c_t.dwHighDateTime << 32) | c_t.dwLowDateTime)

            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            image = ""
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                image = normalize_image_name(buf.value)

            return {"pid": pid, "created_at": created_at, "image": image}
        finally:
            k32.CloseHandle(handle)
    except Exception as exc:
        return {"_indeterminate": True, "reason": f"{type(exc).__name__}: {exc}"}


def _get_process_info_posix(pid):
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart=,comm="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=3,
        )
        if proc.returncode != 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return None
            except Exception as exc:
                return {"_indeterminate": True, "reason": f"{type(exc).__name__}: {exc}"}
            return {"_indeterminate": True, "reason": f"ps exited {proc.returncode}"}
        line = proc.stdout.strip()
        if not line:
            return None
        parts = line.split()
        if len(parts) < 6:
            return {"_indeterminate": True, "reason": "unparseable ps output"}
        created_at = " ".join(parts[:5])
        image = normalize_image_name(" ".join(parts[5:]))
        return {"pid": pid, "created_at": created_at, "image": image}
    except subprocess.TimeoutExpired as exc:
        return {"_indeterminate": True, "reason": f"TimeoutExpired: {exc}"}
    except Exception as exc:
        return {"_indeterminate": True, "reason": f"{type(exc).__name__}: {exc}"}


def get_process_info(pid):
    """Return {'pid', 'created_at', 'image'} for a live process, or None if not running."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == "nt":
        return _get_process_info_win32(pid)
    return _get_process_info_posix(pid)


def query_process_status(pid, info_fn=None):
    """Return ('alive', info_dict), ('not_found', None), or ('indeterminate', reason)."""
    if not isinstance(pid, int) or pid <= 0:
        return ("not_found", None)
    fn = get_process_info if info_fn is None else info_fn
    try:
        info = fn(pid)
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        return ("indeterminate", f"{type(exc).__name__}: {exc}")
    except Exception as exc:
        return ("indeterminate", f"{type(exc).__name__}: {exc}")
    if info is None:
        return ("not_found", None)
    if isinstance(info, dict) and info.get("_indeterminate"):
        return ("indeterminate", str(info.get("reason") or "query_failed"))
    return ("alive", info)


def verify_process_identity(record, live_info, allowed_images):
    """Return True iff live_info matches the pidfile's image allowlist and creation time."""
    if not record or not live_info:
        return False
    live_image = normalize_image_name(live_info.get("image", ""))
    if not live_image or live_image not in allowed_images:
        return False
    expected_image = normalize_image_name(record.get("image", ""))
    if expected_image and live_image != expected_image:
        return False
    expected_created = str(record.get("created_at") or "")
    if expected_created:
        live_created = str(live_info.get("created_at") or "")
        if not live_created or live_created != expected_created:
            return False
    return True


@dataclass(frozen=True)
class VoicePaths:
    """Immutable runtime state paths for a single state directory."""

    state_dir: pathlib.Path

    @classmethod
    def from_state_dir(cls, state_dir):
        return cls(state_dir=pathlib.Path(state_dir))

    @classmethod
    def from_script_dir(cls, script_dir, env=None, platform=None, home=None):
        return cls(
            state_dir=resolve_effective_state_dir(
                script_dir=script_dir,
                env=env,
                platform=platform,
                home=home,
            )
        )

    @property
    def state(self):
        return self.state_dir / ".voice-state"

    @property
    def last_hash(self):
        return self.state_dir / ".voice-last-hash"

    @property
    def pidfile(self):
        return self.state_dir / ".voice-play.pid"

    @property
    def worker_pidfile(self):
        return self.state_dir / ".voice-worker.pid"

    @property
    def error_log(self):
        return self.state_dir / ".voice-last-error.log"

    @property
    def lockfile(self):
        return self.state_dir / ".voice.lock"


class VoiceStateStore:
    """Owns .voice-state, dedup hash store, error log, payloads, and exclusive lock."""

    def __init__(self, paths, *, query_status_fn=None):
        self.paths = paths if isinstance(paths, VoicePaths) else VoicePaths.from_state_dir(paths)
        self._query_status_fn = query_status_fn or query_process_status

    def _is_lock_stale(self, lock_path, stale_s):
        try:
            stat = lock_path.stat()
            age_s = time.time() - stat.st_mtime
            if age_s >= stale_s:
                return True
            if age_s < 0.2:
                return False
        except FileNotFoundError:
            return False
        except Exception:
            return False

        try:
            meta = json.loads(lock_path.read_text(encoding="utf-8"))
            owner_pid = meta.get("pid") if isinstance(meta, dict) else None
            if isinstance(owner_pid, int) and owner_pid > 0 and owner_pid != os.getpid():
                if self._query_status_fn(owner_pid)[0] == "not_found":
                    return True
        except Exception:
            pass
        return False

    @contextmanager
    def voice_lock(self, timeout_s=LOCK_TIMEOUT_S, stale_s=LOCK_STALE_S):
        """Cross-process exclusive lock via O_CREAT|O_EXCL. Fails closed on timeout."""
        lock_path = self.paths.lockfile
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        owner = f"{os.getpid()}-{uuid.uuid4().hex}"
        acquired = False
        last_error = None
        bounded_timeout = max(0.05, float(timeout_s))
        deadline = time.monotonic() + bounded_timeout

        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    payload = json.dumps(
                        {
                            "pid": os.getpid(),
                            "owner": owner,
                            "created_at_ms": int(time.time() * 1000),
                        }
                    )
                    os.write(fd, payload.encode("utf-8"))
                finally:
                    os.close(fd)
                acquired = True
                break
            except (FileExistsError, PermissionError) as exc:
                last_error = exc
                if isinstance(exc, FileExistsError) and self._is_lock_stale(lock_path, stale_s):
                    if _unlink_with_retry(lock_path, attempts=3, delay_s=0.005):
                        if time.monotonic() < deadline:
                            continue
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.015)
            except Exception as exc:
                last_error = exc
                break

        if not acquired:
            detail = (
                f" ({type(last_error).__name__}: {last_error})" if last_error is not None else ""
            )
            raise VoiceLockTimeoutError(
                f"Timed out acquiring voice lock at {lock_path} after {bounded_timeout:.2f}s{detail}"
            )

        acquired_at = time.monotonic()
        try:
            yield True
        finally:
            held_s = time.monotonic() - acquired_at
            should_unlink = True
            if held_s >= (float(stale_s) * 0.5):
                try:
                    raw = json.loads(lock_path.read_text(encoding="utf-8"))
                    should_unlink = not (isinstance(raw, dict) and raw.get("owner") != owner)
                except FileNotFoundError:
                    should_unlink = False
                except Exception:
                    should_unlink = True
            if should_unlink:
                _unlink_with_retry(lock_path)

    def load_state_strict(self, retries=4, delay_s=0.025):
        raw, exists = read_json_retry(self.paths.state, retries=retries, delay_s=delay_s)
        if exists and raw is None:
            return None, True
        return merge_state(raw), exists

    def load_state(self):
        raw, _ = read_json_retry(self.paths.state)
        return merge_state(raw)

    def save_state(self, data):
        payload = merge_state(data)
        try:
            atomic_write_text(self.paths.state, json.dumps(payload, indent=2) + "\n")
        except Exception:
            pass

    def is_playback_enabled(self, allow_disabled=False):
        if allow_disabled:
            return True
        state, _exists = self.load_state_strict()
        if state is None:
            return False
        return bool(state.get("enabled", True))

    def check_and_record_hash(
        self,
        prose_hash,
        session_key="default",
        now=None,
        ttl_s=DEDUP_TTL_S,
        timeout_s=LOCK_TIMEOUT_S,
    ):
        """Return True if prose_hash was already spoken in this session within ttl_s."""
        with self.voice_lock(timeout_s=timeout_s):
            ts_now = time.time() if now is None else float(now)
            raw, _ = read_json_retry(self.paths.last_hash, retries=3, delay_s=0.015)
            entries = {}
            if isinstance(raw, dict):
                src = raw.get("sessions") if isinstance(raw.get("sessions"), dict) else raw
                for k, v in src.items():
                    if isinstance(v, dict) and isinstance(v.get("hash"), str):
                        try:
                            entry_ts = float(v.get("ts", 0))
                        except (TypeError, ValueError):
                            continue
                        if ts_now - entry_ts < max(ttl_s * 2.0, 60.0):
                            entries[str(k)] = {"hash": v["hash"], "ts": entry_ts}

            existing = entries.get(session_key)
            if (
                existing is not None
                and existing.get("hash") == prose_hash
                and (ts_now - existing.get("ts", 0.0)) < ttl_s
            ):
                return True

            entries[session_key] = {"hash": prose_hash, "ts": ts_now}
            if len(entries) > 64:
                sorted_items = sorted(entries.items(), key=lambda kv: kv[1]["ts"], reverse=True)
                entries = dict(sorted_items[:64])

            try:
                atomic_write_text(
                    self.paths.last_hash,
                    json.dumps({"sessions": entries}, indent=2) + "\n",
                )
            except Exception:
                pass
            return False

    def write_error_log(self, entries):
        try:
            if not entries:
                self.paths.error_log.unlink(missing_ok=True)
                return
            lines = [json.dumps(e, ensure_ascii=False) for e in entries]
            atomic_write_text(self.paths.error_log, "\n".join(lines) + "\n")
        except Exception:
            pass

    def sweep_orphan_payloads(self, max_age_s=ORPHAN_PAYLOAD_MAX_AGE_S, now=None):
        """Delete stale transient worker payload files older than max_age_s inside state_dir."""
        root = self.paths.state_dir
        if not root.is_dir():
            return 0
        ts_now = time.time() if now is None else float(now)
        removed = 0
        for candidate in root.glob(".voice-payload-*.txt"):
            if not candidate.is_file():
                continue
            try:
                age_s = ts_now - candidate.stat().st_mtime
                if age_s > float(max_age_s):
                    candidate.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                pass
        return removed

    def create_payload_file(self, prose):
        """Sweep stale payloads and write a transient worker payload inside state_dir."""
        self.paths.state_dir.mkdir(parents=True, exist_ok=True)
        self.sweep_orphan_payloads()
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                prefix=".voice-payload-",
                suffix=".txt",
                dir=str(self.paths.state_dir),
                delete=False,
                encoding="utf-8",
            ) as tf:
                tmp_path = tf.name
                tf.write(prose)
            return tmp_path
        except Exception:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass
            raise


class ProcessController:
    """Owns verified PID file reads/writes, identity checks, termination, and exit waiting."""

    def __init__(self, store, *, query_fn=None, kill_fn=None, wait_fn=None):
        self.store = store
        self._query_fn = query_fn
        self._kill_fn = kill_fn
        self._wait_fn = wait_fn

    @property
    def paths(self):
        return self.store.paths

    def query_status(self, pid):
        if self._query_fn is not None:
            return self._query_fn(pid)
        return query_process_status(pid)

    def read_pidfile(self, path):
        """Parse a JSON pidfile (or legacy plain-int pidfile) into a normalized dict."""
        target = pathlib.Path(path)
        if not target.exists():
            return None
        try:
            text = target.read_text(encoding="utf-8").strip()
        except Exception:
            return None
        if not text:
            return None
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and isinstance(parsed.get("pid"), int) and parsed["pid"] > 0:
                return {
                    "pid": parsed["pid"],
                    "created_at": str(parsed.get("created_at") or ""),
                    "image": normalize_image_name(str(parsed.get("image") or "")),
                    "token": str(parsed.get("token") or ""),
                }
            if isinstance(parsed, int) and parsed > 0:
                return {"pid": parsed, "created_at": "", "image": "", "token": ""}
        except Exception:
            pass
        try:
            pid = int(text)
            if pid > 0:
                return {"pid": pid, "created_at": "", "image": "", "token": ""}
        except ValueError:
            pass
        return None

    def write_pidfile(self, path, pid, token="", image="", created_at=""):
        status, info = (
            self.query_status(pid) if (not created_at or not image) else ("not_found", None)
        )
        live = info if status == "alive" and isinstance(info, dict) else None
        record = {
            "pid": int(pid),
            "created_at": str(created_at or (live.get("created_at") if live else "") or ""),
            "image": normalize_image_name(image or (live.get("image") if live else "")),
            "token": str(token or ""),
        }
        try:
            atomic_write_text(path, json.dumps(record) + "\n")
        except Exception:
            pass
        return record

    def worker_still_owns_pidfile(self, expected_token=None):
        """Return False if worker_pidfile was deleted or replaced by a newer worker."""
        record = self.read_pidfile(self.paths.worker_pidfile)
        if record is None:
            return False
        if record.get("pid") != os.getpid():
            return False
        if expected_token is not None and record.get("token") != expected_token:
            return False
        return True

    def _default_kill(self, pid):
        if os.name == "nt":
            try:
                proc = subprocess.run(
                    ["taskkill", "/F", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                    **windows_hidden_subprocess_kwargs(),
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

    def wait_process_exit(self, pid, expected_created_at="", timeout_s=KILL_WAIT_TIMEOUT_S):
        if self._wait_fn is not None:
            return self._wait_fn(pid, expected_created_at, timeout_s)
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        while time.monotonic() < deadline:
            status, live = self.query_status(pid)
            if status == "not_found":
                return True
            if (
                status == "alive"
                and isinstance(live, dict)
                and expected_created_at
                and str(live.get("created_at") or "") != expected_created_at
            ):
                return True
            time.sleep(0.025)
        status, _ = self.query_status(pid)
        return status == "not_found"

    def kill_pidfile_detailed(self, path, allowed_images, skip_pid=None):
        """Verify image + creation time, terminate matching PID, await exit, then delete pidfile."""
        target = pathlib.Path(path)
        record = self.read_pidfile(target)
        if record is None:
            try:
                target.unlink(missing_ok=True)
            except Exception:
                pass
            return {"status": "not_running", "pid": None}

        pid = record["pid"]
        if pid <= 0 or pid == skip_pid:
            return {"status": "not_running", "pid": None}

        status, live = self.query_status(pid)
        if status == "not_found":
            try:
                target.unlink(missing_ok=True)
            except Exception:
                pass
            return {"status": "not_running", "pid": pid}
        if status != "alive" or not isinstance(live, dict):
            return {"status": "indeterminate", "pid": pid}

        if not verify_process_identity(record, live, allowed_images):
            try:
                target.unlink(missing_ok=True)
            except Exception:
                pass
            return {"status": "mismatch", "pid": pid}

        kill_fn = self._kill_fn or self._default_kill
        if not kill_fn(pid):
            recheck_status, recheck_live = self.query_status(pid)
            expected_created = str(live.get("created_at") or "")
            if recheck_status == "not_found" or (
                recheck_status == "alive"
                and isinstance(recheck_live, dict)
                and expected_created
                and str(recheck_live.get("created_at") or "") != expected_created
            ):
                try:
                    target.unlink(missing_ok=True)
                except Exception:
                    pass
                return {"status": "stopped", "pid": pid}
            return {"status": "kill_failed", "pid": pid}

        exited = self.wait_process_exit(pid, expected_created_at=str(live.get("created_at") or ""))
        if exited:
            try:
                target.unlink(missing_ok=True)
            except Exception:
                pass
            return {"status": "stopped", "pid": pid}
        return {"status": "still_running", "pid": pid}

    def stop_playback_detailed(self, skip_self=False, _locked=False, timeout_s=LOCK_TIMEOUT_S):
        """Stop active worker and player under exclusive lock and return structured status."""
        my_pid = os.getpid() if skip_self else None

        def _run():
            worker_res = self.kill_pidfile_detailed(
                self.paths.worker_pidfile, WORKER_ALLOWED_IMAGES, skip_pid=my_pid
            )
            player_res = self.kill_pidfile_detailed(
                self.paths.pidfile, PLAYER_ALLOWED_IMAGES, skip_pid=my_pid
            )
            stopped = (worker_res["status"] == "stopped") or (player_res["status"] == "stopped")
            statuses = {worker_res["status"], player_res["status"]}
            if "kill_failed" in statuses:
                ok = False
                error = "kill_failed"
                msg = "Failed to terminate active voice process; pidfile preserved."
            elif "still_running" in statuses:
                ok = False
                error = "still_running"
                msg = "Voice process was signalled but is still running; pidfile preserved."
            else:
                ok = True
                error = None
                msg = "Stopped current voice playback." if stopped else "No active voice playback."
            return {
                "ok": ok,
                "stopped": stopped,
                "lock_acquired": True,
                "state_dir": str(self.paths.state_dir),
                "worker": worker_res,
                "player": player_res,
                "error": error,
                "message": msg,
            }

        if _locked:
            return _run()
        try:
            with self.store.voice_lock(timeout_s=timeout_s):
                return _run()
        except VoiceLockTimeoutError as exc:
            return {
                "ok": False,
                "stopped": False,
                "lock_acquired": False,
                "state_dir": str(self.paths.state_dir),
                "worker": {"status": "skipped", "pid": None},
                "player": {"status": "skipped", "pid": None},
                "error": "lock_timeout",
                "message": str(exc),
            }

    def stop_previous(self, skip_self=False, _locked=False, timeout_s=LOCK_TIMEOUT_S):
        """Kill any active prefetch worker and still-playing clip under exclusive lock."""
        res = self.stop_playback_detailed(
            skip_self=skip_self, _locked=_locked, timeout_s=timeout_s
        )
        if not res["ok"] and res.get("error") == "lock_timeout":
            raise VoiceLockTimeoutError(res["message"])
        return res["stopped"]
