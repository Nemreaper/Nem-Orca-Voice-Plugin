# Changelog

## v1.1.3 — December 24, 2026

### Migration: `local.nem-voice` → `nemreaper.nem-voice`

- Adding `"publisher": "nemreaper"` to `orca-plugin.json` changes the Orca plugin identifier from `local.nem-voice` to `nemreaper.nem-voice`.
- Orca treats `local.nem-voice` and `nemreaper.nem-voice` as distinct plugin IDs, so prior plugin settings and trusted-worker approval do not transfer automatically.
- Upgrading from a pre-publisher local install: remove the old plugin (`orca plugin uninstall local.nem-voice`), install `nemreaper.nem-voice`, approve the new trusted-worker fingerprint, and re-apply any custom settings in **Settings → Plugins → Nem Voice**.

### Changes

- Upgraded `voice/speak_response.py` to buffered sentence-group prefetch with per-group timeouts and retries, bounded `ffplay` playback timeouts, session-scoped deduplication with expiry, and speech-rate validation.
- Kept runtime state (`.voice-state`, `.voice-last-hash`, `.voice-play.pid`, `.voice-worker.pid`, `.voice.lock`, `.voice-last-error.log`) out of the plugin folder in a per-user directory (`%LOCALAPPDATA%\NemVoice` on Windows, `~/Library/Application Support/NemVoice` on macOS, `$XDG_STATE_HOME/NemVoice` or `~/.local/state/NemVoice` on Linux; overridable via `NEM_VOICE_STATE_DIR`) for bundled/in-plugin installs, while preserving state beside explicitly configured external `voiceDir` folders outside the plugin, and ran Python with `-B` so the installed plugin tree stays unmodified.
- Fixed Stop button and `--stop` cancellation between sentence groups by tracking worker PIDs (`.voice-worker.pid`), verifying process identity before termination, and coordinating playback with an exclusive lock (`.voice.lock`).
- Added background worker muting (`muteBackground`, enabled by default) with Orca automation and dispatched-worker prompt detection so scheduled runs, subagents, observer sessions, and `NO_REPLY` turns stay silent.
- Standardized the default voice to `en-US-AndrewNeural` at `-10%` speech rate, added automatic fallback to `en-US-AndrewNeural` on zero-audio (`NoAudioReceived` / `ConnectionClosedBeforeAudio`) errors, and replaced removed UK voices `en-GB-RyanNeural` and `en-GB-SoniaNeural` with `en-GB-ThomasNeural` and `en-GB-LibbyNeural` (with automatic aliasing for existing configs).
- Hardened `voice/voice.py test` to verify `edge_tts` import, synthesize in the foreground, and surface subprocess failures in Orca instead of reporting false success, and synced Orca settings to disk immediately on plugin activation.
- Fixed flat release ZIP packaging and added automated `orca-catalog.json` syncing on public `v*` tag releases in `.github/workflows/release.yml`.

## v1.1.2 — December 19, 2026

- Added `cover` metadata (`images/cover.png`) to `orca-plugin.json` matching the Orca plugin manifest schema.
- Added tag-triggered GitHub Release workflow (`.github/workflows/release.yml`) to validate the manifest version against the tag, package `Nem-Orca-Voice-Plugin-v<version>.zip` with runtime/public plugin files only, generate and verify `SHA256SUMS.txt`, and attach both assets to the GitHub Release.
- Removed the Addon Support Discord invite link from `README.md`.

## v1.1.1 — December 16, 2026

- Added MIT `LICENSE` file and `"license": "MIT"` in `orca-plugin.json` for the Orca plugin directory.

## v1.1.0 — December 16, 2026

- Bundled `voice/speak_response.py`, `voice/voice.py`, and `voice/voice_sample.py` in the plugin and defaulted an empty `voiceDir` setting to the bundled folder.
- Added `images/icon.png` and `images/cover.png` artwork and documented installation, requirements, and Stop hook setup in `README.md`.
