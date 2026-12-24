#!/usr/bin/env python3
"""Audition edge-tts voices: synthesize the same line in each and play in order.

Usage:
  python -B voice_sample.py                                          # curated shortlist
  python -B voice_sample.py en-US-AndrewNeural en-GB-ThomasNeural    # specific voices
  python -B voice_sample.py --rate -15% en-US-AndrewNeural           # custom speech rate
"""
import argparse
import asyncio
import os
import pathlib
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import speak_response as sr

FFPLAY = sr.find_ffplay()

SHORTLIST = [
    "en-US-AndrewNeural",   # M, warm conversational
    "en-US-EmmaNeural",     # F, light conversational
    "en-US-BrianNeural",    # M, casual
    "en-US-AriaNeural",     # F, classic assistant
    "en-GB-ThomasNeural",   # M, British
    "en-GB-LibbyNeural",    # F, British
]
SENTENCE = (
    "This is how I would read your Orca agent responses out loud. "
    "How does this voice feel to you?"
)


def resolve_rate(rate=None):
    if rate is not None:
        if not sr.is_valid_rate(rate):
            raise ValueError(
                f"Invalid speech rate {rate!r}. Expected format like -10%, +0%, or +15%."
            )
        return rate.strip()
    state = sr.load_state()
    return sr.sanitize_rate(state.get("rate") or sr.DEFAULT_RATE)


async def main(voices, rate=None):
    ffplay = FFPLAY if FFPLAY is not None else sr.find_ffplay()
    if not ffplay:
        print(
            "ERROR: ffplay not found on PATH or in WinGet FFmpeg packages. "
            "Install FFmpeg to audition voices.",
            file=sys.stderr,
        )
        return 1

    try:
        import edge_tts
    except Exception as exc:
        print(
            f"ERROR: edge_tts import failed ({type(exc).__name__}: {exc}). "
            "Install with: pip install edge-tts",
            file=sys.stderr,
        )
        return 1

    try:
        use_rate = resolve_rate(rate)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    for v in voices:
        resolved = sr.resolve_voice(v)
        name = resolved.split("-")[-1].replace("MultilingualNeural", "").replace("Neural", "")
        text = "Hi, I'm %s. %s" % (name, SENTENCE)
        fd, path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)
        try:
            await edge_tts.Communicate(text, resolved, rate=use_rate).save(path)
            print("Now playing: %s (%s)" % (resolved, use_rate), flush=True)
            subprocess.run(
                [ffplay, "-nodisp", "-autoexit", "-loglevel", "quiet", path],
                check=False,
                timeout=sr.FFPLAY_MIN_TIMEOUT_S,
            )
        except Exception as e:
            print("[%s] failed: %s" % (resolved, e), file=sys.stderr)
        finally:
            try:
                os.unlink(path)
            except Exception:
                pass
    return 0


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Audition edge-tts voices using Nem Voice's configured speech rate."
    )
    parser.add_argument(
        "--rate",
        default=None,
        help="Override speech rate delta (defaults to .voice-state rate or -10%%).",
    )
    parser.add_argument(
        "voices",
        nargs="*",
        help="Voice IDs to audition (defaults to curated shortlist).",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    ns = parse_args(sys.argv[1:])
    sys.exit(asyncio.run(main(ns.voices or SHORTLIST, rate=ns.rate)))
