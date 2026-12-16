#!/usr/bin/env python3
"""Control Nem Voice readback across Claude Code, Antigravity (Orca), and Codex.

Usage:
  voice.py [on|off|toggle|stop|status|test]
  voice.py voice <edge-tts-voice-name>   (e.g. en-US-AndrewNeural)
  voice.py rate <delta>                  (e.g. +15%, +0%, +25%)
  voice.py mute-bg <on|off>              (mute background workers/automations)
"""
import sys
import pathlib

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import speak_response as sr


def main():
    args = sys.argv[1:]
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
        state["voice"] = args[1]
        sr.save_state(state)
        print(f"Voice set to {state['voice']}")
    elif cmd == "rate" and len(args) >= 2:
        state["rate"] = args[1]
        sr.save_state(state)
        print(f"Speech rate set to {state['rate']}")
    elif cmd == "mute-bg" and len(args) >= 2:
        val = args[1].lower() in ("on", "true", "1", "yes")
        state["mute_background"] = val
        sr.save_state(state)
        print(f"Mute background workers/automations: {'ON' if val else 'OFF'}")
    elif cmd == "test":
        ffp = sr.find_ffplay()
        if not ffp:
            print("ERROR: ffplay.exe not found.")
            sys.exit(1)
        sr.spawn_worker(
            "Andrew voice online. Orca readback is ready.",
            voice=state.get("voice"),
            rate=state.get("rate"),
        )
        print(f"Playing test line with {state['voice']} @ {state['rate']} via {ffp}")
    elif cmd == "status":
        ffp = sr.find_ffplay()
        print(
            f"Voice output: {'ON' if state.get('enabled') else 'OFF'} | "
            f"voice={state.get('voice')} | rate={state.get('rate')} | "
            f"mute_bg={'ON' if state.get('mute_background', True) else 'OFF'} | "
            f"ffplay={'OK' if ffp else 'MISSING'}"
        )
    else:
        print(
            "Usage: voice.py [on|off|toggle|stop|status|test|voice <name>|rate <delta>|mute-bg <on|off>]"
        )


if __name__ == "__main__":
    main()
