#!/usr/bin/env python3
"""Audition edge-tts voices: synthesize the same line in each and play in order.

Usage:
  python -B voice_sample.py                                          # curated shortlist
  python -B voice_sample.py en-US-AndrewNeural en-GB-ThomasNeural    # specific voices
  python -B voice_sample.py --rate -5% en-US-AndrewNeural            # custom speech rate
"""
import argparse
import asyncio
import pathlib
import sys

sys.dont_write_bytecode = True

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import voice_playback as vp  # noqa: E402
import voice_runtime as vr  # noqa: E402

FFPLAY = vr.find_ffplay()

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


def resolve_rate(rate=None, *, store=None):
    if rate is not None:
        if not vr.is_valid_rate(rate):
            raise ValueError(
                f"Invalid speech rate {rate!r}. Expected format like -5%, +0%, or +15%."
            )
        return rate.strip()
    active_store = store or vr.VoiceStateStore(vr.VoicePaths.from_script_dir(HERE))
    state = active_store.load_state()
    return vr.sanitize_rate(state.get("rate") or vr.DEFAULT_RATE)


async def main(
    voices,
    rate=None,
    *,
    ffplay=None,
    communicate_factory=None,
    play_fn=None,
    store=None,
    controller=None,
):
    resolved_ffplay = ffplay if ffplay is not None else (FFPLAY or vr.find_ffplay())
    if not resolved_ffplay:
        print(
            "ERROR: ffplay not found on PATH or in WinGet FFmpeg packages. "
            "Install FFmpeg to audition voices.",
            file=sys.stderr,
        )
        return 1

    active_store = store or vr.VoiceStateStore(vr.VoicePaths.from_script_dir(HERE))
    active_controller = controller or vr.ProcessController(active_store)

    if communicate_factory is None:
        edge_tts_mod, _err = vp.import_edge_tts(active_store)
        if edge_tts_mod is None:
            return 1
        communicate_factory = edge_tts_mod.Communicate

    try:
        use_rate = resolve_rate(rate, store=active_store)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    session = vp.PlaybackSession(
        active_store,
        active_controller,
        allow_disabled=True,
        ffplay=resolved_ffplay,
        communicate_factory=communicate_factory,
        play_fn=play_fn,
    )
    try:
        for v in voices:
            resolved = vr.resolve_voice(v)
            name = vr.short_voice_label(resolved)
            text = f"Hi, I'm {name}. {SENTENCE}"
            print(f"Now playing: {resolved} ({use_rate})", flush=True)
            try:
                summary = await session.run_async(
                    text, resolved, use_rate, write_error_log=False
                )
                if summary.get("stopped"):
                    break
                if summary.get("groups_played", 0) == 0 and summary.get("errors"):
                    err = summary["errors"][0].get("error", "UnknownError")
                    print(f"[{resolved}] failed: {err}", file=sys.stderr)
            except Exception as exc:
                print(f"[{resolved}] failed: {exc}", file=sys.stderr)
    finally:
        session.release()
    return 0


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Audition edge-tts voices using Nem Voice's configured speech rate."
    )
    parser.add_argument(
        "--rate",
        default=None,
        help="Override speech rate delta (defaults to .voice-state rate or -5%%).",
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
