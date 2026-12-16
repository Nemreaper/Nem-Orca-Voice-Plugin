#!/usr/bin/env python3
"""Speak the last assistant response aloud via streaming edge-tts -> ffplay.

Supports Stop hooks from Claude Code, Antigravity (AGY in Orca), and Codex.

Modes:
  (no args)        Stop-hook mode. Reads hook JSON from stdin, extracts and
                   cleans the last assistant reply, and spawns a detached worker
                   to synthesize + play it. Never blocks, never raises (always
                   exits 0). Emits {"decision":""} on stdout for Antigravity hooks.
  --worker FILE    Worker mode. Reads prose from FILE, streams edge-tts -> ffplay,
                   then cleans up. Runs detached from the hook.
  --stop           Immediately stops any currently playing readback.

State lives in .voice-state next to this file (shared with voice.py and the
Orca Nem Voice plugin).
"""
import glob
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
STATE = HERE / ".voice-state"
PIDFILE = HERE / ".voice-play.pid"

DEFAULT_VOICE = "en-US-AndrewMultilingualNeural"
DEFAULT_RATE = "+15%"

# Microsoft stopped serving audio on legacy non-multilingual short names (close 1006);
# transparently upgrade them to their identical MultilingualNeural equivalents.
VOICE_ALIASES = {
    "en-US-AndrewNeural": "en-US-AndrewMultilingualNeural",
    "en-US-AvaNeural": "en-US-AvaMultilingualNeural",
    "en-US-BrianNeural": "en-US-BrianMultilingualNeural",
    "en-US-EmmaNeural": "en-US-EmmaMultilingualNeural",
}

DEFAULT_STATE = {
    "enabled": True,
    "voice": DEFAULT_VOICE,
    "rate": DEFAULT_RATE,
    "mute_background": True,
    "last_hash": "",
}


def find_ffplay():
    """Locate ffplay.exe dynamically so WinGet FFmpeg upgrades never break TTS."""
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


def load_state():
    merged = dict(DEFAULT_STATE)
    try:
        raw = json.loads(STATE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            merged.update(raw)
    except Exception:
        pass
    return merged


def save_state(d):
    try:
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
        os.replace(tmp, STATE)
    except Exception:
        try:
            STATE.write_text(json.dumps(d, indent=2), encoding="utf-8")
        except Exception:
            pass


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
    last_in = str(data.get("lastUserInput") or "").lstrip()
    for prefix in (
        "[Automation",
        "[Orca: a scheduled",
        "[Orca: cron",
        "[Message]",
        "[Orca: worker",
    ):
        if last_in.startswith(prefix):
            return True
    return False


def spawn_worker(prose, voice=None, rate=None):
    tf = tempfile.NamedTemporaryFile(
        "w", suffix=".txt", delete=False, encoding="utf-8"
    )
    tf.write(prose)
    tf.close()

    exe = sys.executable
    pyw = pathlib.Path(exe).with_name("pythonw.exe")
    if pyw.exists():
        exe = str(pyw)

    cmd = [exe, str(pathlib.Path(__file__).resolve()), "--worker", tf.name]
    if voice:
        cmd.extend(["--voice", voice])
    if rate:
        cmd.extend(["--rate", rate])

    DETACHED = 0x00000008
    NEW_GROUP = 0x00000200
    NO_WINDOW = 0x08000000
    try:
        subprocess.Popen(
            cmd,
            creationflags=DETACHED | NEW_GROUP | NO_WINDOW,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except Exception:
        pass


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
        state = load_state()
        if not state.get("enabled", True):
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
        if h == state.get("last_hash"):
            return
        state["last_hash"] = h
        save_state(state)

        spawn_worker(
            prose,
            voice=state.get("voice") or DEFAULT_VOICE,
            rate=state.get("rate") or DEFAULT_RATE,
        )
    finally:
        if is_agy:
            try:
                sys.stdout.write('{"decision":""}\n')
                sys.stdout.flush()
            except Exception:
                pass


def stop_previous():
    """Kill any still-playing clip so a new response doesn't overlap it."""
    try:
        pid = int(PIDFILE.read_text(encoding="utf-8").strip())
        subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass
    try:
        PIDFILE.unlink(missing_ok=True)
    except Exception:
        pass


def worker_mode(textfile, voice=None, rate=None):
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
        return

    ffplay = find_ffplay()
    if not ffplay:
        return

    state = load_state()
    raw_voice = voice or state.get("voice") or DEFAULT_VOICE
    use_voice = VOICE_ALIASES.get(raw_voice, raw_voice)
    use_rate = rate or state.get("rate") or DEFAULT_RATE

    import asyncio
    import queue
    import threading
    import edge_tts

    stop_previous()
    try:
        proc = subprocess.Popen(
            [
                ffplay,
                "-nodisp",
                "-autoexit",
                "-loglevel",
                "quiet",
                "-af",
                "apad=pad_dur=0.8",
                "-i",
                "pipe:0",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return
    try:
        PIDFILE.write_text(str(proc.pid), encoding="utf-8")
    except Exception:
        pass

    q = queue.Queue()

    def feed():
        while True:
            data = q.get()
            if data is None:
                break
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except Exception:
                break

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()

    async def pump():
        async for chunk in edge_tts.Communicate(prose, use_voice, rate=use_rate).stream():
            if chunk["type"] == "audio":
                q.put(chunk["data"])

    try:
        asyncio.run(pump())
        try:
            (HERE / ".voice-last-error.log").unlink(missing_ok=True)
        except Exception:
            pass
    except Exception as exc:
        try:
            (HERE / ".voice-last-error.log").write_text(
                f"{type(exc).__name__}: {exc}\n", encoding="utf-8"
            )
        except Exception:
            pass
    finally:
        q.put(None)
        try:
            writer.join()
        except Exception:
            pass
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait()
        except Exception:
            pass
        try:
            if PIDFILE.exists() and PIDFILE.read_text(encoding="utf-8").strip() == str(proc.pid):
                PIDFILE.unlink(missing_ok=True)
        except Exception:
            pass


def main():
    try:
        args = sys.argv[1:]
        if "--stop" in args:
            stop_previous()
        elif len(args) >= 2 and args[0] == "--worker":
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
            worker_mode(args[1], voice=voice, rate=rate)
        else:
            hook_mode()
    except Exception:
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
