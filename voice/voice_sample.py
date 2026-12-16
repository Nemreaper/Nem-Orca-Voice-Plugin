#!/usr/bin/env python3
"""Audition edge-tts voices: synthesize the same line in each and play in order.

Usage:
  python voice_sample.py                                  # curated shortlist
  python voice_sample.py en-US-AndrewNeural en-GB-RyanNeural   # specific voices
"""
import sys
import os
import asyncio
import shutil
import tempfile
import subprocess

import edge_tts

import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import speak_response as sr

FFPLAY = sr.find_ffplay()

SHORTLIST = [
    "en-US-AndrewNeural",   # M, warm conversational
    "en-US-EmmaNeural",     # F, light conversational
    "en-US-BrianNeural",    # M, casual
    "en-US-AriaNeural",     # F, classic assistant
    "en-GB-RyanNeural",     # M, British
    "en-GB-SoniaNeural",    # F, British
]
SENTENCE = (
    "This is how I would read your Claude Code responses out loud. "
    "How does this voice feel to you?"
)


async def main(voices):
    for v in voices:
        name = v.split("-")[-1].replace("Neural", "")
        text = "Hi, I'm %s. %s" % (name, SENTENCE)
        fd, path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)
        try:
            await edge_tts.Communicate(text, v).save(path)
            print("Now playing: " + v, flush=True)
            subprocess.run(
                [FFPLAY, "-nodisp", "-autoexit", "-loglevel", "quiet", path]
            )
        except Exception as e:
            print("[%s] failed: %s" % (v, e))
        finally:
            try:
                os.unlink(path)
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:] or SHORTLIST))
