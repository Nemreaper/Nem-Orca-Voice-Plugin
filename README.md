# Nem Voice (Orca Plugin)

![Illustrated Nem Voice cover: Orca chat reading a reply aloud, with the Nem Voice settings panel](images/cover.png)

*Illustration of Nem Voice reading an Orca reply aloud, with its settings panel and status bar toggle.*

Orca plugin that reads your AI agents' final replies aloud with Microsoft `edge-tts` Neural voices
(default `en-US-AndrewNeural` at `-5%` / `0.95x`). It adds a status bar toggle, hotkeys, and Orca Settings
controls, and bundles the Python voice scripts in `voice/`, so it works on its own.

## Requirements

- **Windows playback control:** Detached worker spawning (`pythonw.exe`), `ffplay` WinGet auto-discovery, and native Win32 process-identity checks target Windows. Runtime state directory resolution is cross-platform (`%LOCALAPPDATA%\NemVoice` on Windows, `~/Library/Application Support/NemVoice` on macOS, `$XDG_STATE_HOME/NemVoice` or `~/.local/state/NemVoice` on Linux; `NEM_VOICE_STATE_DIR` always overrides both bundled and external folders).
- Orca 1.4.300 or later.
- Python 3 on `PATH` as `python` (or `python3` on non-Windows).
- `edge-tts`: `pip install edge-tts`
- `ffplay` from FFmpeg for audio playback: `winget install Gyan.FFmpeg`, or any FFmpeg build with
  `ffplay` on `PATH`.

## Install

1. Clone the repo: `git clone https://github.com/Nemreaper/Nem-Orca-Voice-Plugin.git`
2. Install it into Orca: `orca plugin install Nem-Orca-Voice-Plugin`. This is a trusted-worker
   plugin, so Orca prints a fingerprint. Run the command again with `--approve <fingerprint>`.
3. Run **Nem Voice: Test Current Voice** from the command palette to hear a test line.

### Upgrading from `local.nem-voice`

Earlier local installs (before `"publisher": "nemreaper"` was added) registered under the plugin ID
`local.nem-voice`. Current installs register as `nemreaper.nem-voice`. Because Orca treats them as
separate plugin IDs, settings and trust approvals do not migrate automatically:

1. Uninstall the legacy local ID: `orca plugin uninstall local.nem-voice`
2. Install `nemreaper.nem-voice` and approve the new trusted-worker fingerprint when prompted.
3. Re-apply any custom voice, rate, or scripts-folder settings in **Settings → Plugins → Nem Voice**.

## Hook it up to your agents

The plugin controls readback. The speaking itself runs from your agent's Stop hook, which calls
`speak_response.py` after each reply. Point the hook at the voice scripts folder:

```json
{
  "hooks": {
    "Stop": [
      { "hooks": [{ "type": "command", "command": "python -B \"<voice folder>/speak_response.py\"" }] }
    ]
  }
}
```

That is the Claude Code form (`~/.claude/settings.json`). The same command works as a Stop hook
for Codex and Antigravity.

The bundled scripts live inside Orca's install folder for the plugin, which changes on every
update. When using the bundled scripts (empty **Voice scripts folder**), runtime state
(`.voice-state`, `.voice-last-hash`, PID files, lockfile, transient worker payloads, and error log)
is stored outside the plugin in your per-user state directory (`%LOCALAPPDATA%\NemVoice` on
Windows, `~/Library/Application Support/NemVoice` on macOS, `$XDG_STATE_HOME/NemVoice` or
`~/.local/state/NemVoice` on Linux) so the plugin tree is never modified. For a hook path that stays
put, copy `voice/` to a fixed folder outside the plugin, set **Voice scripts folder** in the plugin
settings to that external folder (state then lives beside those external scripts), and point the
hook there. Setting `NEM_VOICE_STATE_DIR` overrides state location in both bundled and external
modes so TypeScript and Python always agree on one state directory.

## Controls

- **Status bar:** Click `Voice: Andrew` / `Voice: OFF` to toggle readback. Click `Stop TTS` to cut
  off active speech.
- **Shortcuts:** `Ctrl+Alt+V` (`Cmd+Alt+V` on macOS; `Mod+Alt+V`) toggles readback. `Ctrl+Alt+X`
  (`Cmd+Alt+X` on macOS; `Mod+Alt+X`) stops active playback immediately.
- **Settings → Plugins → Nem Voice:** Change voice (`en-US-AndrewNeural`, `Ava`, `Brian`, `Emma`,
  `Aria`, `Thomas`, `Libby`, `Natasha`), speech rate, background-worker muting, and the voice scripts
  folder. Changes sync immediately to `.voice-state` in your active state directory.
- **Command line:** `python -B voice/voice.py [on|off|toggle|stop [--json] [--timeout <sec>]|status|test|voice <name>|rate <delta>|mute-bg <on|off>]`.
  Run `python -B voice/voice_sample.py [--rate <delta>] [voices...]` to audition voices.

## More Nem projects

**Editor Themes:**
- [Nem Obsidian for Orca](https://github.com/Nemreaper/Nem-Obsidian-Orca) · [Nem Obsidian for VS Code](https://github.com/Nemreaper/Nem-Obsidian-VSCode)

**WoW Addons & Tools**:
- [Nem: DPS Alerts](https://github.com/Nemreaper/NemDpsAlerts) · [Nem: Tank Alerts](https://github.com/Nemreaper/NemTankAlerts) · [Nem: Healer Alerts](https://github.com/Nemreaper/NemHealerAlerts) · [Nem: Pet Alerts](https://github.com/Nemreaper/NemPetAlerts) · [Nem: UI Swap](https://github.com/Nemreaper/NemUISwap)
- [Nem WoW Keybinds](https://github.com/Nemreaper/Nem-WoW-Keybinds) · [Nem WoW Forever Keybinds](https://github.com/Nemreaper/Nem-WoW-Forever-Keybinds) · [Nem Sim Coach](https://github.com/Nemreaper/Nem-Sim-Coach) · [Nem PvP Coach](https://github.com/Nemreaper/Nem-PvP-Coach) · [Nem: Blitz Caller](https://github.com/Nemreaper/Nem-Blitz-Caller)
