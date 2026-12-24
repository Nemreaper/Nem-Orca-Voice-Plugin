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
import asyncio
from contextlib import contextmanager
import ctypes
import datetime
import glob
import hashlib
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

HERE = pathlib.Path(__file__).resolve().parent
_SCRIPT_PATH = str(pathlib.Path(__file__).resolve())


def _is_windows():
    return os.name == "nt"

DEFAULT_VOICE = "en-US-AndrewNeural"
DEFAULT_RATE = "-10%"
RATE_RE = re.compile(r"^[+-]\d+%$")

# Sentence-group buffering & prefetch tuning
FIRST_GROUP_MAX_CHARS = 160
NEXT_GROUP_MAX_CHARS = 260
PREFETCH_AHEAD = 2
PREFETCH_CONCURRENCY = 1
GROUP_FETCH_TIMEOUT_S = 12.0
GROUP_MAX_RETRIES = 2
GROUP_RETRY_BACKOFF_S = 0.6

# Deduplication, locking, and playback timeout bounds
DEDUP_TTL_S = 30.0
LOCK_TIMEOUT_S = 3.0
LOCK_STALE_S = 10.0
KILL_WAIT_TIMEOUT_S = 2.0
FFPLAY_MIN_TIMEOUT_S = 30.0
FFPLAY_MAX_TIMEOUT_S = 120.0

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


def resolve_state_dir(env=None, platform=None, home=None):
    """Resolve the per-user runtime state directory identically to src/worker.ts."""
    env_map = os.environ if env is None else env
    plat = sys.platform if platform is None else platform
    home_dir = pathlib.Path.home() if home is None else pathlib.Path(home)

    override = str(env_map.get("NEM_VOICE_STATE_DIR", "") or "").strip()
    if override:
        return pathlib.Path(override).expanduser()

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


def resolve_effective_state_dir(script_dir=HERE, env=None, platform=None, home=None):
    """Use per-user state dir when running inside a plugin bundle (or when
    NEM_VOICE_STATE_DIR is set); use script_dir directly when running from an
    explicit external scripts folder outside the plugin root.
    """
    env_map = os.environ if env is None else env
    override = str(env_map.get("NEM_VOICE_STATE_DIR", "") or "").strip()
    if override:
        return pathlib.Path(override).expanduser()

    base = pathlib.Path(script_dir).resolve()
    if (base.parent / "orca-plugin.json").is_file() or (base / "orca-plugin.json").is_file():
        return resolve_state_dir(env=env_map, platform=platform, home=home)
    return base


STATE_DIR = resolve_effective_state_dir()
STATE = STATE_DIR / ".voice-state"
LAST_HASH_FILE = STATE_DIR / ".voice-last-hash"
PIDFILE = STATE_DIR / ".voice-play.pid"
WORKER_PIDFILE = STATE_DIR / ".voice-worker.pid"
ERROR_LOG = STATE_DIR / ".voice-last-error.log"
LOCKFILE = STATE_DIR / ".voice.lock"


def configure_state_dir(path):
    """Redirect all runtime state file globals to a specific directory (primarily for tests)."""
    global STATE_DIR, STATE, LAST_HASH_FILE, PIDFILE, WORKER_PIDFILE, ERROR_LOG, LOCKFILE
    STATE_DIR = pathlib.Path(path)
    STATE = STATE_DIR / ".voice-state"
    LAST_HASH_FILE = STATE_DIR / ".voice-last-hash"
    PIDFILE = STATE_DIR / ".voice-play.pid"
    WORKER_PIDFILE = STATE_DIR / ".voice-worker.pid"
    ERROR_LOG = STATE_DIR / ".voice-last-error.log"
    LOCKFILE = STATE_DIR / ".voice.lock"
    return STATE_DIR


def is_valid_rate(rate):
    """Return True if rate matches ^[+-]\\d+%$ (e.g. -10%, +0%, +15%)."""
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


def _atomic_write_text(path, content):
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


def _read_json_retry(path, retries=4, delay_s=0.025):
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


def _merge_state(raw):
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


def load_state_strict(retries=4, delay_s=0.025):
    """Load .voice-state with retries.

    Returns (state_dict | None, exists_on_disk: bool).
    If .voice-state exists on disk but is unreadable/corrupt, returns (None, True)
    so callers can fail silent instead of overriding a muted state with defaults.
    """
    raw, exists = _read_json_retry(STATE, retries=retries, delay_s=delay_s)
    if exists and raw is None:
        return None, True
    return _merge_state(raw), exists


def load_state():
    """Load .voice-state merged with defaults (for CLI display/editing)."""
    raw, _ = _read_json_retry(STATE)
    return _merge_state(raw)


def save_state(d):
    """Persist user settings to .voice-state atomically (excluding dedup hash)."""
    payload = _merge_state(d)
    try:
        _atomic_write_text(STATE, json.dumps(payload, indent=2) + "\n")
    except Exception:
        pass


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


def check_and_record_hash(prose_hash, session_key="default", now=None, ttl_s=DEDUP_TTL_S):
    """Return True if prose_hash was already spoken in this session within ttl_s.

    Otherwise record the hash in LAST_HASH_FILE (separate from .voice-state) and
    return False.
    """
    ts_now = time.time() if now is None else float(now)
    raw, _ = _read_json_retry(LAST_HASH_FILE, retries=3, delay_s=0.015)
    entries = {}
    if isinstance(raw, dict):
        # Accept either {session_key: {hash, ts}} or nested {"sessions": {...}}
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
    # Cap stored sessions to keep the file tiny.
    if len(entries) > 64:
        sorted_items = sorted(entries.items(), key=lambda kv: kv[1]["ts"], reverse=True)
        entries = dict(sorted_items[:64])

    try:
        _atomic_write_text(
            LAST_HASH_FILE,
            json.dumps({"sessions": entries}, indent=2) + "\n",
        )
    except Exception:
        pass
    return False


def _is_lock_stale(lock_path, stale_s):
    try:
        stat = lock_path.stat()
        if (time.time() - stat.st_mtime) >= stale_s:
            return True
    except FileNotFoundError:
        return False
    except Exception:
        return False

    try:
        meta = json.loads(lock_path.read_text(encoding="utf-8"))
        owner_pid = meta.get("pid") if isinstance(meta, dict) else None
        if isinstance(owner_pid, int) and owner_pid > 0 and owner_pid != os.getpid():
            if query_process_status(owner_pid)[0] == "not_found":
                return True
    except Exception:
        pass
    return False


@contextmanager
def _voice_lock(timeout_s=LOCK_TIMEOUT_S, stale_s=LOCK_STALE_S):
    """Cross-process exclusive lock shared with src/worker.ts via O_CREAT|O_EXCL."""
    lock_path = pathlib.Path(LOCKFILE)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    owner = f"{os.getpid()}-{uuid.uuid4().hex}"
    acquired = False
    deadline = time.monotonic() + max(0.05, float(timeout_s))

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
        except FileExistsError:
            if _is_lock_stale(lock_path, stale_s):
                try:
                    lock_path.unlink(missing_ok=True)
                    continue
                except Exception:
                    pass
            if time.monotonic() >= deadline:
                break
            time.sleep(0.025)
        except Exception:
            break

    try:
        yield acquired
    finally:
        if acquired:
            try:
                raw = json.loads(lock_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("owner") == owner:
                    lock_path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
            except Exception:
                try:
                    lock_path.unlink(missing_ok=True)
                except Exception:
                    pass


def normalize_image_name(name):
    """Normalize a process image path/name for cross-tool comparison."""
    if not isinstance(name, str) or not name.strip():
        return ""
    base = name.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def query_process_status(pid):
    """Return ('alive', info_dict), ('not_found', None), or ('indeterminate', reason).

    When the process query times out or fails to determine state, returns
    ('indeterminate', reason) so callers preserve the pidfile rather than
    silently deleting it.
    """
    if not isinstance(pid, int) or pid <= 0:
        return ("not_found", None)
    try:
        info = get_process_info(pid)
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        return ("indeterminate", f"{type(exc).__name__}: {exc}")
    except Exception as exc:
        return ("indeterminate", f"{type(exc).__name__}: {exc}")
    if info is None:
        return ("not_found", None)
    if isinstance(info, dict) and info.get("_indeterminate"):
        return ("indeterminate", str(info.get("reason") or "query_failed"))
    return ("alive", info)


def get_process_info(pid):
    """Return {'pid', 'created_at', 'image'} for a live process, or None if not running."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == "nt":
        return _get_process_info_win32(pid)
    return _get_process_info_posix(pid)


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
        # lstart is 5 whitespace-separated fields (e.g. "Tue Dec 23 19:30:00 2026")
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


def _read_pidfile(path):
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


def _write_pidfile(path, pid, token="", image="", created_at=""):
    status, info = query_process_status(pid) if (not created_at or not image) else ("not_found", None)
    live = info if status == "alive" and isinstance(info, dict) else None
    record = {
        "pid": int(pid),
        "created_at": str(created_at or (live.get("created_at") if live else "") or ""),
        "image": normalize_image_name(image or (live.get("image") if live else "")),
        "token": str(token or ""),
    }
    try:
        _atomic_write_text(path, json.dumps(record) + "\n")
    except Exception:
        pass
    return record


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


def _wait_process_exit(pid, expected_created_at="", timeout_s=KILL_WAIT_TIMEOUT_S):
    """Wait until pid exits (or its creation time changes due to PID reuse)."""
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    while time.monotonic() < deadline:
        status, live = query_process_status(pid)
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
    status, _ = query_process_status(pid)
    return status == "not_found"


_FENCE = re.compile(r"```.*?```", re.DOTALL)
_TILDE = re.compile(r"~~~.*?~~~", re.DOTALL)


def to_prose(md):
    """Strip markdown down to speakable prose: drop code, paths, URLs, markup."""
    t = _FENCE.sub(" ", md)
    t = _TILDE.sub(" ", t)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"file:///\S+", " ", t)
    t = re.sub(r"[A-Za-z]:\\[^\s]+", " ", t)
    t = re.sub(r"(?m)^[\s|:\-]+$", "", t)
    t = t.replace("|", ", ")
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", t)
    t = re.sub(r"(?m)^\s*>\s?", "", t)
    t = re.sub(r"(?m)^\s*[-*+]\s+", "", t)
    t = re.sub(r"(?m)^\s*\d+\.\s+", "", t)
    t = re.sub(r"[*_~#>]{1,3}", "", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{2,}", "\n", t)
    return t.strip()


_ABBREV_RE = re.compile(
    r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|e\.g|i\.e|No|Fig|Eq|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.$",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r'(?<=[.!?])(?:["\'\)\]\u201d\u2019]+)?\s+')
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[,;:])\s+|\s+(?:—|--|-)\s+")


def _split_sentences(text):
    """Split prose into sentences while preserving abbreviations and decimals."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []
    sentences = []
    for para in normalized.split("\n"):
        para = re.sub(r"\s+", " ", para).strip()
        if not para:
            continue
        raw_parts = _SENTENCE_SPLIT_RE.split(para)
        merged = []
        for part in raw_parts:
            part = part.strip()
            if not part:
                continue
            if merged and _ABBREV_RE.search(merged[-1]):
                merged[-1] = f"{merged[-1]} {part}"
            else:
                merged.append(part)
        sentences.extend(merged)
    return sentences


def _split_by_words(text, max_chars):
    words = text.split()
    chunks = []
    cur = ""
    for w in words:
        if len(w) > max_chars:
            if cur:
                chunks.append(cur)
                cur = ""
            for i in range(0, len(w), max_chars):
                chunks.append(w[i : i + max_chars])
        elif not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= max_chars:
            cur = f"{cur} {w}"
        else:
            chunks.append(cur)
            cur = w
    if cur:
        chunks.append(cur)
    return chunks


def _split_long_piece(piece, max_chars):
    """Split an oversized sentence on clause boundaries, then word boundaries."""
    piece = piece.strip()
    if len(piece) <= max_chars:
        return [piece] if piece else []

    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(piece) if c.strip()]
    if len(clauses) > 1:
        packed = []
        cur = ""
        for clause in clauses:
            if len(clause) > max_chars:
                if cur:
                    packed.append(cur)
                    cur = ""
                packed.extend(_split_by_words(clause, max_chars))
            elif not cur:
                cur = clause
            elif len(cur) + 1 + len(clause) <= max_chars:
                cur = f"{cur} {clause}"
            else:
                packed.append(cur)
                cur = clause
        if cur:
            packed.append(cur)
        return packed

    return _split_by_words(piece, max_chars)


def split_into_groups(
    text,
    first_max=FIRST_GROUP_MAX_CHARS,
    next_max=NEXT_GROUP_MAX_CHARS,
):
    """Split prose into short sentence groups for fast first-sound and zero stalls.

    Group 1 is kept short (<= first_max, typically the first sentence) so playback
    starts quickly. Subsequent groups combine 1-2 sentences up to next_max, with
    clause/word fallback if a single sentence is oversized.
    """
    sentences = _split_sentences(text)
    if not sentences:
        return []

    groups = []
    cur = ""
    cur_sentences = 0

    for sent in sentences:
        is_first = len(groups) == 0
        limit = first_max if is_first else next_max
        max_sents = 1 if is_first else 2

        if len(sent) > limit:
            if cur:
                groups.append(cur)
                cur = ""
                cur_sentences = 0
                is_first = len(groups) == 0
                limit = first_max if is_first else next_max
            pieces = _split_long_piece(sent, limit)
            if is_first and len(pieces) > 1:
                groups.append(pieces[0])
                remainder = " ".join(pieces[1:])
                groups.extend(_split_long_piece(remainder, next_max))
            else:
                groups.extend(pieces)
            continue

        if not cur:
            cur = sent
            cur_sentences = 1
        elif cur_sentences < max_sents and len(cur) + 1 + len(sent) <= limit:
            cur = f"{cur} {sent}"
            cur_sentences += 1
        else:
            groups.append(cur)
            cur = sent
            cur_sentences = 1

    if cur:
        groups.append(cur)

    return groups


def last_claude_text(transcript_path):
    """Extract the most recent assistant text blocks from a Claude Code JSONL."""
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return ""
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") != "assistant":
            continue
        content = obj.get("message", {}).get("content", [])
        if isinstance(content, str) and content.strip():
            return content.strip()
        if isinstance(content, list):
            parts = [
                b.get("text", "")
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            joined = "\n".join(p for p in parts if p).strip()
            if joined:
                return joined
    return ""


def last_claude_user_text(transcript_path):
    """Extract the most recent user text prompt from a Claude Code JSONL."""
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return ""
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") != "user":
            continue
        content = obj.get("message", {}).get("content", [])
        if isinstance(content, str) and content.strip():
            return content.strip()
        if isinstance(content, list):
            parts = [
                b.get("text", "")
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            joined = "\n".join(p for p in parts if p).strip()
            if joined:
                return joined
    return ""


def last_agy_text(transcript_path):
    """Extract the most recent final reply from an Antigravity transcript.jsonl."""
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return ""
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") == "PLANNER_RESPONSE":
            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    return ""


def last_agy_user_text(transcript_path):
    """Extract the most recent user prompt from an Antigravity transcript.jsonl."""
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return ""
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") == "USER_INPUT":
            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    return ""


def last_codex_text(transcript_path):
    """Extract the most recent assistant message from a Codex session JSONL."""
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return ""
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") == "response_item":
            payload = obj.get("payload") or {}
            if payload.get("type") == "message" and payload.get("role") == "assistant":
                parts = []
                for c in payload.get("content") or []:
                    if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                        txt = c.get("text", "")
                        if txt:
                            parts.append(txt)
                joined = "\n".join(parts).strip()
                if joined:
                    return joined
    return ""


def last_codex_user_text(transcript_path):
    """Extract the most recent user prompt from a Codex session JSONL."""
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return ""
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") == "response_item":
            payload = obj.get("payload") or {}
            if payload.get("type") == "message" and payload.get("role") == "user":
                content = payload.get("content")
                if isinstance(content, str) and content.strip():
                    return content.strip()
                parts = []
                for c in content or []:
                    if isinstance(c, dict) and c.get("type") in ("input_text", "text"):
                        txt = c.get("text", "")
                        if txt:
                            parts.append(txt)
                joined = "\n".join(parts).strip()
                if joined:
                    return joined
        elif obj.get("type") == "event_msg":
            payload = obj.get("payload") or {}
            if payload.get("type") == "user_message":
                msg = payload.get("message")
                if isinstance(msg, str) and msg.strip():
                    return msg.strip()
    return ""


_BACKGROUND_PREFIXES = (
    "[Automation",
    "[Orca: a scheduled",
    "[Orca: cron",
    "[Message]",
    "[Orca: worker",
)


def is_background_prompt(text):
    """Return True if a user prompt carries an Orca automation or dispatched-worker preamble."""
    if not isinstance(text, str):
        return False
    cleaned = text.lstrip()
    if cleaned.startswith("<USER_REQUEST>"):
        cleaned = cleaned[len("<USER_REQUEST>") :].lstrip()
    if not cleaned:
        return False
    for prefix in _BACKGROUND_PREFIXES:
        if cleaned.startswith(prefix):
            return True
    head = cleaned[:800]
    if "You are working inside Orca, a multi-agent IDE. You are a dispatched worker." in head[:500]:
        return True
    if "You are a dispatched worker." in head and any(
        marker in head
        for marker in (
            "Your task ID is:",
            "Your coordinator's Orca session ID is:",
            "Your Orca session ID is:",
        )
    ):
        return True
    return False


def is_background_run(data):
    """Return True when this Stop event belongs to a background worker/automation."""
    for var in (
        "ORCA_AUTOMATION_ID",
        "ORCA_DISPATCH_ID",
        "ORCA_TASK_ID",
        "CLAUDE_CODE_SUBAGENT",
    ):
        if os.environ.get(var):
            return True
    cwd = str(data.get("cwd") or "").lower()
    if "claude-mem-observer-sessions" in cwd or ("claude-mem" in cwd and "observer-sessions" in cwd):
        return True
    if is_background_prompt(data.get("lastUserInput") or ""):
        return True

    agy_tp = data.get("transcriptPath")
    if isinstance(agy_tp, str) and agy_tp and os.path.exists(agy_tp):
        if is_background_prompt(last_agy_user_text(agy_tp)):
            return True

    tp = data.get("transcript_path")
    if isinstance(tp, str) and tp and os.path.exists(tp):
        latest_user = last_claude_user_text(tp) or last_codex_user_text(tp)
        if is_background_prompt(latest_user):
            return True

    return False


def spawn_worker(prose, voice=None, rate=None):
    """Spawn a detached --worker subprocess with -B, cleaning up temp file on failure."""
    tmp_path = None
    try:
        tf = tempfile.NamedTemporaryFile(
            "w", suffix=".txt", delete=False, encoding="utf-8"
        )
        tmp_path = tf.name
        with tf:
            tf.write(prose)
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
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
    env["NEM_VOICE_STATE_DIR"] = str(STATE_DIR)

    popen_kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "env": env,
    }
    if _is_windows():
        DETACHED = 0x00000008
        NEW_GROUP = 0x00000200
        NO_WINDOW = 0x08000000
        popen_kwargs["creationflags"] = DETACHED | NEW_GROUP | NO_WINDOW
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


def hook_mode():
    raw_in = ""
    try:
        raw_in = sys.stdin.read()
        data = json.loads(raw_in) if raw_in.strip() else {}
    except Exception:
        data = {}

    # Detect Antigravity (AGY) Stop hook by camelCase keys
    is_agy = (
        "transcriptPath" in data
        or "hookEventName" in data
        or "terminationReason" in data
        or "conversationId" in data
    )

    try:
        # Fail-silent if .voice-state exists on disk but is unreadable/corrupt.
        state, _exists = load_state_strict()
        if state is None or not state.get("enabled", True):
            return
        if state.get("mute_background", True) and is_background_run(data):
            return

        raw_text = ""
        if is_agy:
            reason = str(data.get("terminationReason") or "")
            if reason and reason not in ("NO_TOOL_CALL", "TERMINAL_STEP_TYPE"):
                return
            tp = data.get("transcriptPath")
            if tp and os.path.exists(tp):
                raw_text = last_agy_text(tp)
        elif isinstance(data.get("last_assistant_message"), str) and data["last_assistant_message"].strip():
            raw_text = data["last_assistant_message"].strip()
        else:
            tp = data.get("transcript_path")
            if tp and os.path.exists(tp):
                raw_text = last_claude_text(tp) or last_codex_text(tp)

        stripped = raw_text.strip()
        if not stripped or stripped == "NO_REPLY" or stripped.startswith("NO_REPLY\n"):
            return

        prose = to_prose(stripped)
        if len(prose) < 2:
            return

        h = hashlib.sha1(prose.encode("utf-8")).hexdigest()
        session_key = get_session_key(data)
        if check_and_record_hash(h, session_key=session_key):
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


def _kill_pidfile(path, allowed_images, skip_pid=None):
    """Verify image + creation time, terminate matching PID, await exit, then delete pidfile.

    If process-status verification is indeterminate (e.g. timed out), preserve the pidfile
    rather than deleting it blindly so a subsequent stop can still terminate playback.
    """
    target = pathlib.Path(path)
    record = _read_pidfile(target)
    if record is None:
        try:
            target.unlink(missing_ok=True)
        except Exception:
            pass
        return False

    pid = record["pid"]
    if pid <= 0 or pid == skip_pid:
        return False

    status, live = query_process_status(pid)
    if status == "not_found":
        try:
            target.unlink(missing_ok=True)
        except Exception:
            pass
        return False
    if status != "alive" or not isinstance(live, dict):
        # Indeterminate (timeout/query error): fail safe by preserving pidfile without blind kill.
        return False

    if not verify_process_identity(record, live, allowed_images):
        # PID was reused by an unrelated process; do NOT kill it.
        try:
            target.unlink(missing_ok=True)
        except Exception:
            pass
        return False

    killed = False
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            killed = True
        except Exception:
            killed = False
    else:
        try:
            os.kill(pid, signal.SIGKILL)
            killed = True
        except ProcessLookupError:
            killed = False
        except Exception:
            killed = False

    if not killed:
        return False

    exited = _wait_process_exit(pid, expected_created_at=str(live.get("created_at") or ""))
    if exited:
        try:
            target.unlink(missing_ok=True)
        except Exception:
            pass
    return killed


def stop_previous(skip_self=False, _locked=False):
    """Kill any active prefetch worker and still-playing clip under exclusive lock."""
    my_pid = os.getpid() if skip_self else None
    if _locked:
        w = _kill_pidfile(WORKER_PIDFILE, WORKER_ALLOWED_IMAGES, skip_pid=my_pid)
        p = _kill_pidfile(PIDFILE, PLAYER_ALLOWED_IMAGES, skip_pid=my_pid)
        return w or p
    with _voice_lock():
        w = _kill_pidfile(WORKER_PIDFILE, WORKER_ALLOWED_IMAGES, skip_pid=my_pid)
        p = _kill_pidfile(PIDFILE, PLAYER_ALLOWED_IMAGES, skip_pid=my_pid)
        return w or p


def _write_error_log(entries):
    """Atomically write structured error records to .voice-last-error.log, or clear if empty."""
    try:
        if not entries:
            ERROR_LOG.unlink(missing_ok=True)
            return
        lines = [json.dumps(e, ensure_ascii=False) for e in entries]
        _atomic_write_text(ERROR_LOG, "\n".join(lines) + "\n")
    except Exception:
        pass


_ZERO_AUDIO_EXC_NAMES = frozenset({"NoAudioReceived", "ConnectionClosedBeforeAudio"})


def _is_zero_audio_error(exc):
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


async def fetch_group_audio(
    text,
    voice,
    rate,
    *,
    group_index=0,
    timeout_s=GROUP_FETCH_TIMEOUT_S,
    max_retries=GROUP_MAX_RETRIES,
    backoff_s=GROUP_RETRY_BACKOFF_S,
    communicate_factory=None,
    stop_event=None,
    fallback_voice=DEFAULT_VOICE,
):
    """Fetch 100% of a sentence group's MP3 bytes with timeout, bounded retries,
    and automatic fallback to DEFAULT_VOICE when a non-default voice yields zero audio.

    Never returns partial/truncated bytes. Returns (audio_bytes | None, meta_dict).
    """
    if communicate_factory is None:
        import edge_tts

        communicate_factory = edge_tts.Communicate

    safe_rate = sanitize_rate(rate)
    t_start = time.perf_counter()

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
                    comm = communicate_factory(text, target_voice, rate=safe_rate)
                    async for chunk in comm.stream():
                        if stop_event is not None and stop_event.is_set():
                            raise asyncio.CancelledError()
                        if chunk.get("type") == "audio":
                            data = chunk.get("data")
                            if data:
                                buf.extend(data)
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
                if _is_zero_audio_error(exc):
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

    # P1-11: Fall back to DEFAULT_VOICE on zero audio from a non-default voice.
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


def _compute_ffplay_timeout(audio_bytes):
    """Compute a bounded playback timeout for a single audio buffer."""
    estimated = (len(audio_bytes) / 4000.0) + 15.0
    return max(FFPLAY_MIN_TIMEOUT_S, min(FFPLAY_MAX_TIMEOUT_S, estimated))


def _worker_still_owns_pidfile(expected_token=None):
    """Return False if WORKER_PIDFILE was deleted or replaced by a newer worker."""
    record = _read_pidfile(WORKER_PIDFILE)
    if record is None:
        return False
    if record.get("pid") != os.getpid():
        return False
    if expected_token is not None and record.get("token") != expected_token:
        return False
    return True


def _is_playback_enabled(allow_disabled=False):
    """Return True iff playback is permitted by .voice-state (fails silent if unreadable)."""
    if allow_disabled:
        return True
    state, _exists = load_state_strict()
    if state is None:
        return False
    return bool(state.get("enabled", True))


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
    """Play a complete MP3 byte buffer via ffplay synchronously with bounded wait timeout.

    Rechecks enabled + worker ownership under exclusive lock immediately before
    launching ffplay. Returns True if playback completed normally, False otherwise.
    """
    if stop_event is not None and stop_event.is_set():
        return False

    pad = "0.5" if is_last else "0.05"
    popen_kwargs = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW

    with _voice_lock():
        if stop_event is not None and stop_event.is_set():
            return False
        if worker_token is not None and not _worker_still_owns_pidfile(worker_token):
            return False
        if not _is_playback_enabled(allow_disabled=allow_disabled):
            return False

        try:
            proc = subprocess.Popen(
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
            _write_error_log(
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
        _write_pidfile(PIDFILE, proc.pid, token=worker_token or "", image="ffplay")

    timeout = (
        float(wait_timeout_s)
        if wait_timeout_s is not None
        else _compute_ffplay_timeout(audio_bytes)
    )
    timed_out = False
    rc = 1
    try:
        if proc.stdin is not None:
            try:
                proc.stdin.write(audio_bytes)
                proc.stdin.flush()
            except Exception:
                pass
            try:
                proc.stdin.close()
            except Exception:
                pass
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
            _write_error_log(
                [
                    {
                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "error": f"TimeoutError: ffplay exceeded {timeout:.1f}s wait timeout",
                    }
                ]
            )
    finally:
        if proc_holder is not None and proc_holder.get("proc") is proc:
            proc_holder["proc"] = None
        with _voice_lock():
            rec = _read_pidfile(PIDFILE)
            if rec is not None and rec.get("pid") == proc.pid:
                try:
                    PIDFILE.unlink(missing_ok=True)
                except Exception:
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
    max_retries=GROUP_MAX_RETRIES,
    backoff_s=GROUP_RETRY_BACKOFF_S,
    write_error_log=True,
    fallback_voice=DEFAULT_VOICE,
):
    """Split prose into sentence groups, prefetch ahead into full buffers, and play.

    Each group starts playing ONLY after 100% of its MP3 bytes have arrived.
    Returns a summary dict with timing, retry/skip counts, fallback info, and errors.
    """
    groups = split_into_groups(prose, first_max=first_max, next_max=next_max)
    safe_rate = sanitize_rate(rate)
    active_voice = resolve_voice(voice)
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
                max_retries=max_retries,
                backoff_s=backoff_s,
                communicate_factory=communicate_factory,
                stop_event=stop_event,
                fallback_voice=fallback_voice,
            )

    def _schedule_up_to(current_idx):
        limit = min(len(groups), current_idx + max(1, int(prefetch_ahead)) + 1)
        for j in range(current_idx, limit):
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
        _schedule_up_to(0)
        for idx in range(len(groups)):
            if stop_event.is_set():
                stopped = True
                break
            _schedule_up_to(idx)
            try:
                audio, meta = await tasks[idx]
            except asyncio.CancelledError:
                stopped = True
                break

            total_retries += meta.get("retries", 0)
            if meta.get("fallback_used"):
                fallback_used = True
                active_voice = meta.get("voice") or fallback_voice or DEFAULT_VOICE

            if audio is None:
                groups_skipped += 1
                errors.append(meta)
                continue

            if stop_event.is_set():
                stopped = True
                break

            # Ensure upcoming groups are scheduled while this group plays
            _schedule_up_to(idx + 1)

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

    if write_error_log:
        if errors:
            _write_error_log(errors)
        elif not stopped and groups_played > 0:
            _write_error_log([])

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


def _import_edge_tts():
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
        _write_error_log(
            [
                {
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "error": msg,
                }
            ]
        )
        return None, msg


def run_foreground_test(
    prose,
    voice=None,
    rate=None,
    *,
    ffplay=None,
    communicate_factory=None,
    play_fn=None,
):
    """Verify edge_tts import, synthesize, and play a test line in the foreground.

    Returns (exit_code: int, message: str).
    """
    ffp = ffplay if ffplay is not None else find_ffplay()
    if not ffp:
        msg = (
            "ERROR: ffplay not found on PATH or in WinGet FFmpeg packages. "
            "Install FFmpeg to play audio."
        )
        print(msg, file=sys.stderr)
        _write_error_log(
            [
                {
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "error": msg,
                }
            ]
        )
        return 1, msg

    if communicate_factory is None:
        edge_tts_mod, err = _import_edge_tts()
        if edge_tts_mod is None:
            return 1, err
        communicate_factory = edge_tts_mod.Communicate

    state = load_state()
    use_voice = resolve_voice(voice or state.get("voice") or DEFAULT_VOICE)
    use_rate = sanitize_rate(rate or state.get("rate") or DEFAULT_RATE)

    my_token = uuid.uuid4().hex
    with _voice_lock():
        stop_previous(skip_self=True, _locked=True)
        _write_pidfile(WORKER_PIDFILE, os.getpid(), token=my_token)

    proc_holder = {"proc": None}

    async def _run():
        stop_event = asyncio.Event()

        async def _default_play(audio_bytes, _idx, is_last):
            if stop_event.is_set() or not _worker_still_owns_pidfile(my_token):
                stop_event.set()
                return False
            ok = await asyncio.to_thread(
                _play_buffer_sync,
                audio_bytes,
                ffp,
                is_last,
                proc_holder,
                stop_event,
                worker_token=my_token,
                allow_disabled=True,
            )
            if not ok or not _worker_still_owns_pidfile(my_token):
                stop_event.set()
                return False
            return True

        return await synthesize_and_play(
            prose,
            use_voice,
            use_rate,
            play_fn=play_fn or _default_play,
            communicate_factory=communicate_factory,
            stop_event=stop_event,
            write_error_log=True,
        )

    try:
        summary = asyncio.run(_run())
    except Exception as exc:
        msg = f"ERROR: {type(exc).__name__}: {exc}"
        print(msg, file=sys.stderr)
        _write_error_log(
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
        proc = proc_holder.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        with _voice_lock():
            if _worker_still_owns_pidfile(my_token):
                try:
                    WORKER_PIDFILE.unlink(missing_ok=True)
                except Exception:
                    pass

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


def worker_mode(textfile, voice=None, rate=None, *, allow_disabled=False, communicate_factory=None):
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

    # P1-2: Claim worker pid + generation token under exclusive lock BEFORE heavy imports.
    my_token = uuid.uuid4().hex
    with _voice_lock():
        if not _is_playback_enabled(allow_disabled=allow_disabled):
            return 0
        stop_previous(skip_self=True, _locked=True)
        _write_pidfile(WORKER_PIDFILE, os.getpid(), token=my_token)

    proc_holder = {"proc": None}
    try:
        ffplay = find_ffplay()
        if not ffplay:
            msg = (
                "ERROR: ffplay not found on PATH or in WinGet FFmpeg packages. "
                "Install FFmpeg to play audio."
            )
            print(msg, file=sys.stderr)
            _write_error_log(
                [
                    {
                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "error": msg,
                    }
                ]
            )
            return 1

        if communicate_factory is None:
            edge_tts_mod, _err = _import_edge_tts()
            if edge_tts_mod is None:
                return 1
            communicate_factory = edge_tts_mod.Communicate

        state, _exists = load_state_strict()
        if state is None:
            if not allow_disabled:
                return 0
            state = dict(DEFAULT_STATE)
        if not allow_disabled and not state.get("enabled", True):
            return 0

        use_voice = resolve_voice(voice or state.get("voice") or DEFAULT_VOICE)
        use_rate = sanitize_rate(rate or state.get("rate") or DEFAULT_RATE)

        async def _run():
            stop_event = asyncio.Event()

            def _request_stop(*_args):
                stop_event.set()
                proc = proc_holder.get("proc")
                if proc is not None and proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass

            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    signal.signal(sig, _request_stop)
                except Exception:
                    pass

            async def _play_group(audio_bytes, _idx, is_last):
                if stop_event.is_set() or not _worker_still_owns_pidfile(my_token):
                    stop_event.set()
                    return False
                if not _is_playback_enabled(allow_disabled=allow_disabled):
                    stop_event.set()
                    return False
                ok = await asyncio.to_thread(
                    _play_buffer_sync,
                    audio_bytes,
                    ffplay,
                    is_last,
                    proc_holder,
                    stop_event,
                    worker_token=my_token,
                    allow_disabled=allow_disabled,
                )
                if not ok or not _worker_still_owns_pidfile(my_token):
                    stop_event.set()
                    return False
                return True

            return await synthesize_and_play(
                prose,
                use_voice,
                use_rate,
                play_fn=_play_group,
                communicate_factory=communicate_factory,
                stop_event=stop_event,
                write_error_log=True,
            )

        try:
            summary = asyncio.run(_run())
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            print(f"ERROR: {msg}", file=sys.stderr)
            _write_error_log(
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
    finally:
        proc = proc_holder.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        with _voice_lock():
            if _worker_still_owns_pidfile(my_token):
                try:
                    WORKER_PIDFILE.unlink(missing_ok=True)
                except Exception:
                    pass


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
