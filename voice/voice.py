#!/usr/bin/env python3
"""Control Nem Voice readback across Claude Code, Antigravity (Orca), and Codex.

Usage:
  voice.py [on|off|toggle|stop|status|test]
  voice.py voice <edge-tts-voice-name>   (e.g. en-US-AndrewNeural)
  voice.py rate <delta>                  (e.g. -10%, +0%, +15%)
  voice.py mute-bg <on|off>              (mute background workers/automations)
"""
import sys
import pathlib

sys.dont_write_bytecode = True

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import speak_response as sr


def short_voice_label(voice):
    last = (voice or sr.DEFAULT_VOICE).split("-")[-1]
    for suffix in ("MultilingualNeural", "Neural"):
        if last.endswith(suffix):
            last = last[: -len(suffix)]
            break
    return last or "Voice"


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    cmd = args[0].lower() if args else "toggle"
    state = sr.load_state()

    if cmd == "on":
        state["enabled"] = True
        sr.save_state(state)
        print(f"Voice output is now ON ({state['voice']} @ {state['rate']})")
    elif cmd == "off":
        state["enabled"] = False
        sr.save_state(state)
        sr.stop_previous()
        print("Voice output is now OFF")
    elif cmd == "toggle":
        state["enabled"] = not state.get("enabled", True)
        sr.save_state(state)
        if not state["enabled"]:
            sr.stop_previous()
        print(
            f"Voice output is now {'ON' if state['enabled'] else 'OFF'} "
            f"({state['voice']} @ {state['rate']})"
        )
    elif cmd == "stop":
        sr.stop_previous()
        print("Stopped current voice playback.")
    elif cmd == "voice" and len(args) >= 2:
        resolved = sr.resolve_voice(args[1])
        state["voice"] = resolved
        sr.save_state(state)
        if resolved != args[1]:
            print(f"Voice set to {resolved} (aliased from {args[1]})")
        else:
            print(f"Voice set to {resolved}")
    elif cmd == "rate" and len(args) >= 2:
        candidate = args[1].strip()
        if not sr.is_valid_rate(candidate):
            print(
                f"ERROR: Invalid speech rate {args[1]!r}. "
                "Expected format like -10%, +0%, or +15% (^[+-]\\d+%$).",
                file=sys.stderr,
            )
            sys.exit(1)
        state["rate"] = candidate
        sr.save_state(state)
        print(f"Speech rate set to {state['rate']}")
    elif cmd == "mute-bg" and len(args) >= 2:
        val = args[1].lower() in ("on", "true", "1", "yes")
        state["mute_background"] = val
        sr.save_state(state)
        print(f"Mute background workers/automations: {'ON' if val else 'OFF'}")
    elif cmd == "test":
        active_voice = sr.resolve_voice(state.get("voice") or sr.DEFAULT_VOICE)
        active_rate = sr.sanitize_rate(state.get("rate") or sr.DEFAULT_RATE)
        voice_label = short_voice_label(active_voice)
        rc, msg = sr.run_foreground_test(
            f"{voice_label} voice online. Orca readback is ready.",
            voice=active_voice,
            rate=active_rate,
        )
        if rc != 0:
            sys.exit(rc)
        print(msg)
    elif cmd == "status":
        ffp = sr.find_ffplay()
        print(
            f"Voice output: {'ON' if state.get('enabled') else 'OFF'} | "
            f"voice={state.get('voice')} | rate={state.get('rate')} | "
            f"mute_bg={'ON' if state.get('mute_background', True) else 'OFF'} | "
            f"ffplay={'OK' if ffp else 'MISSING'} | "
            f"state_dir={sr.STATE_DIR}"
        )
    else:
        print(
            "Usage: voice.py [on|off|toggle|stop|status|test|voice <name>|rate <delta>|mute-bg <on|off>]"
        )


if __name__ == "__main__":
    main()
