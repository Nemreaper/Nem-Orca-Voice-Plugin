#!/usr/bin/env python3
"""Global-free reverse tail transcript parsing, prose sanitization, and sentence grouping."""

import json
import os
import re
import sys

sys.dont_write_bytecode = True

TAIL_CHUNK_BYTES = 65536
FIRST_GROUP_MAX_CHARS = 240
NEXT_GROUP_MAX_CHARS = 320

_FENCE = re.compile(r"```.*?```", re.DOTALL)
_TILDE = re.compile(r"~~~.*?~~~", re.DOTALL)
_NUMBERED_BOT_ROLES = (
    r"Director|Strategist|Designer|Architect|Developer|Auditor|Publisher|Assistant"
)
_NUMBERED_BOT_NAME_RE = re.compile(rf"\b([1-9]\d?)\.[ \t]+({_NUMBERED_BOT_ROLES})\b")
_LINE_START_NUMBER_RE = re.compile(r"^\d+\.$")
_TRAILING_BOT_NUM_RE = re.compile(r"(?:^|\s)[1-9]\d?\.$")
_LEADING_BOT_ROLE_RE = re.compile(rf"^(?:{_NUMBERED_BOT_ROLES})\b")
_ABBREV_RE = re.compile(
    r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|e\.g|i\.e|No|Fig|Eq|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.$",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r'(?<=[.!?])(?:["\'\)\]\u201d\u2019]+)?\s+')
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[,;:])\s+|\s+(?:—|--|-)\s+")

_BACKGROUND_PREFIXES = (
    "[Automation",
    "[Orca: a scheduled",
    "[Orca: cron",
    "[Message]",
    "[Orca: worker",
)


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
    # Normalize bare numbered bot names (e.g. 2. Strategist -> 2 Strategist) before list stripping.
    t = _NUMBERED_BOT_NAME_RE.sub(r"\1 \2", t)
    t = re.sub(r"(?m)^[ \t]*\d+\.[ \t]+", "", t)
    # Preserve intra-word underscores as spoken spaces before stripping markdown emphasis.
    t = re.sub(r"(?<=[A-Za-z0-9])_+(?=[A-Za-z0-9])", " ", t)
    t = re.sub(r"[*_~#>]{1,3}", "", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{2,}", "\n", t)
    return t.strip()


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
            if merged and (
                _ABBREV_RE.search(merged[-1])
                or _LINE_START_NUMBER_RE.fullmatch(merged[-1])
                or (
                    _TRAILING_BOT_NUM_RE.search(merged[-1])
                    and _LEADING_BOT_ROLE_RE.match(part)
                )
            ):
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
    """Split prose into short sentence groups for fast first-sound and zero stalls."""
    sentences = _split_sentences(text)
    if not sentences:
        return []

    groups = []
    cur = ""

    for sent in sentences:
        is_first = len(groups) == 0
        limit = first_max if is_first else next_max

        if len(sent) > limit:
            if cur:
                groups.append(cur)
                cur = ""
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
        elif len(cur) + 1 + len(sent) <= limit:
            cur = f"{cur} {sent}"
        else:
            groups.append(cur)
            cur = sent

    if cur:
        groups.append(cur)

    return groups


def iter_jsonl_reverse(transcript_path, chunk_size=TAIL_CHUNK_BYTES):
    """Yield non-empty decoded lines from a JSONL file in reverse order using 64 KB tail chunks."""
    step = max(1, int(chunk_size))
    try:
        with open(transcript_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            carry = b""
            while pos > 0:
                read_len = min(step, pos)
                pos -= read_len
                f.seek(pos)
                block = f.read(read_len) + carry
                parts = block.split(b"\n")
                carry = parts[0]
                for raw_line in reversed(parts[1:]):
                    line = raw_line.rstrip(b"\r").decode("utf-8", errors="replace").strip()
                    if line:
                        yield line
            if carry:
                line = carry.rstrip(b"\r").decode("utf-8", errors="replace").strip()
                if line:
                    yield line
    except Exception:
        return


def _claude_content_text(content):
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


def extract_claude_turn(transcript_path, *, chunk_size=TAIL_CHUNK_BYTES):
    """Extract (latest_assistant_text, latest_user_text) from Claude Code JSONL in one reverse pass."""
    assistant_text = ""
    user_text = ""
    for line in iter_jsonl_reverse(transcript_path, chunk_size=chunk_size):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        kind = obj.get("type")
        if kind == "assistant" and not assistant_text:
            text = _claude_content_text(obj.get("message", {}).get("content", []))
            if text:
                assistant_text = text
        elif kind == "user" and not user_text:
            text = _claude_content_text(obj.get("message", {}).get("content", []))
            if text:
                user_text = text
        if assistant_text and user_text:
            break
    return assistant_text, user_text


def extract_agy_turn(transcript_path, *, chunk_size=TAIL_CHUNK_BYTES):
    """Extract (latest_assistant_text, latest_user_text) from Antigravity JSONL in one reverse pass."""
    assistant_text = ""
    user_text = ""
    for line in iter_jsonl_reverse(transcript_path, chunk_size=chunk_size):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        kind = obj.get("type")
        if kind == "PLANNER_RESPONSE" and not assistant_text:
            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                assistant_text = content.strip()
        elif kind == "USER_INPUT" and not user_text:
            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                user_text = content.strip()
        if assistant_text and user_text:
            break
    return assistant_text, user_text


def extract_codex_turn(transcript_path, *, chunk_size=TAIL_CHUNK_BYTES):
    """Extract (latest_assistant_text, latest_user_text) from Codex JSONL in one reverse pass."""
    assistant_text = ""
    user_text = ""
    for line in iter_jsonl_reverse(transcript_path, chunk_size=chunk_size):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        kind = obj.get("type")
        if kind == "response_item":
            payload = obj.get("payload") or {}
            if payload.get("type") == "message":
                role = payload.get("role")
                if role == "assistant" and not assistant_text:
                    parts = [
                        c.get("text", "")
                        for c in (payload.get("content") or [])
                        if isinstance(c, dict) and c.get("type") in ("output_text", "text")
                    ]
                    joined = "\n".join(p for p in parts if p).strip()
                    if joined:
                        assistant_text = joined
                elif role == "user" and not user_text:
                    content = payload.get("content")
                    if isinstance(content, str) and content.strip():
                        user_text = content.strip()
                    else:
                        parts = [
                            c.get("text", "")
                            for c in (content or [])
                            if isinstance(c, dict) and c.get("type") in ("input_text", "text")
                        ]
                        joined = "\n".join(p for p in parts if p).strip()
                        if joined:
                            user_text = joined
        elif kind == "event_msg" and not user_text:
            payload = obj.get("payload") or {}
            if payload.get("type") == "user_message":
                msg = payload.get("message")
                if isinstance(msg, str) and msg.strip():
                    user_text = msg.strip()
        if assistant_text and user_text:
            break
    return assistant_text, user_text


def last_claude_text(transcript_path):
    """Extract the most recent assistant text blocks from a Claude Code JSONL."""
    for line in iter_jsonl_reverse(transcript_path):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("type") == "assistant":
            text = _claude_content_text(obj.get("message", {}).get("content", []))
            if text:
                return text
    return ""


def last_claude_user_text(transcript_path):
    """Extract the most recent user text prompt from a Claude Code JSONL."""
    for line in iter_jsonl_reverse(transcript_path):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("type") == "user":
            text = _claude_content_text(obj.get("message", {}).get("content", []))
            if text:
                return text
    return ""


def last_agy_text(transcript_path):
    """Extract the most recent final reply from an Antigravity transcript.jsonl."""
    for line in iter_jsonl_reverse(transcript_path):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("type") == "PLANNER_RESPONSE":
            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    return ""


def last_agy_user_text(transcript_path):
    """Extract the most recent user prompt from an Antigravity transcript.jsonl."""
    for line in iter_jsonl_reverse(transcript_path):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("type") == "USER_INPUT":
            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    return ""


def last_codex_text(transcript_path):
    """Extract the most recent assistant message from a Codex session JSONL."""
    for line in iter_jsonl_reverse(transcript_path):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("type") == "response_item":
            payload = obj.get("payload") or {}
            if payload.get("type") == "message" and payload.get("role") == "assistant":
                parts = [
                    c.get("text", "")
                    for c in (payload.get("content") or [])
                    if isinstance(c, dict) and c.get("type") in ("output_text", "text")
                ]
                joined = "\n".join(p for p in parts if p).strip()
                if joined:
                    return joined
    return ""


def last_codex_user_text(transcript_path):
    """Extract the most recent user prompt from a Codex session JSONL."""
    for line in iter_jsonl_reverse(transcript_path):
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "response_item":
            payload = obj.get("payload") or {}
            if payload.get("type") == "message" and payload.get("role") == "user":
                content = payload.get("content")
                if isinstance(content, str) and content.strip():
                    return content.strip()
                parts = [
                    c.get("text", "")
                    for c in (content or [])
                    if isinstance(c, dict) and c.get("type") in ("input_text", "text")
                ]
                joined = "\n".join(p for p in parts if p).strip()
                if joined:
                    return joined
        elif obj.get("type") == "event_msg":
            payload = obj.get("payload") or {}
            if payload.get("type") == "user_message":
                msg = payload.get("message")
                if isinstance(msg, str) and msg.strip():
                    return msg.strip()
    return ""


def extract_transcript_turn(data, *, is_agy=False):
    """Extract (assistant_text, user_text) in a single reverse tail scan for hook payloads."""
    if is_agy:
        tp = data.get("transcriptPath")
        if isinstance(tp, str) and tp and os.path.exists(tp):
            return extract_agy_turn(tp)
        return "", ""

    tp = data.get("transcript_path")
    direct_assistant = (
        data["last_assistant_message"].strip()
        if isinstance(data.get("last_assistant_message"), str)
        and data["last_assistant_message"].strip()
        else ""
    )
    if isinstance(tp, str) and tp and os.path.exists(tp):
        assistant_text, user_text = extract_claude_turn(tp)
        if not assistant_text and not user_text:
            assistant_text, user_text = extract_codex_turn(tp)
        elif not user_text:
            user_text = last_codex_user_text(tp)
        return direct_assistant or assistant_text, user_text
    return direct_assistant, ""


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


def is_background_run(data, *, preextracted_user=None):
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
    if preextracted_user is not None:
        return is_background_prompt(preextracted_user)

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
