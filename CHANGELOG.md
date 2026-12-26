# Changelog

## v1.2.3 — December 25, 2026

- Added strict runtime validation for nested `PythonStopPayload` fields and fixed a `SubprocessRunner` synchronous-throw temporal dead zone bug in `src/worker.ts`.
- Hardened Windows `taskkill` exit-code handling and already-exited process re-query race safety, plus Python resource hygiene (`SIM115`) in the voice backend.

## v1.2.2 — December 25, 2026

- Eliminated the ~15-second inter-sentence pause during `edge-tts` readback:
  - Disabled `edge_tts.Communicate`'s nested inner retry loop (`max_retries=0` when supported) so retries are owned cleanly by `fetch_group_audio` without 3x3 retry amplification.
  - Added a per-chunk idle timeout (`CHUNK_IDLE_TIMEOUT_S = 10.0`) alongside `GROUP_FETCH_TIMEOUT_S = 20.0` so stalled WebSocket streams fail fast while active long-group synthesis completes cleanly.
  - Removed the artificial 1-sentence / 2-sentence cap in `split_into_groups()` with bounded `240` / `320` character group caps (`FIRST_GROUP_MAX_CHARS = 240`, `NEXT_GROUP_MAX_CHARS = 320`) and post-synthesis prefetch scheduling, keeping normal replies in a single WebSocket and overlapping lookahead prefetch cleanly on long replies.
- Fixed mid-phrase sentence splitting on numbered bot names (`1. Director` through `8. Assistant`, both bare and backtick-wrapped) and list markers in `voice/voice_transcripts.py` without breaking decimals (`1.2.1`, `12.1.7`, `0.95`, `3.5`) or genuine sentence boundaries.
- Added regression tests covering numbered bot names, single-group normal replies, `max_retries=0` forwarding, per-chunk idle timeouts, and concurrent lookahead prefetch during blocking `ffplay` playback.

## v1.2.1 — December 25, 2026

- Hardened Windows subprocess launching across the voice pipeline to eliminate console/terminal window flashes via a shared `windows_hidden_subprocess_kwargs()` helper (`CREATE_NO_WINDOW` plus `STARTUPINFO` `STARTF_USESHOWWINDOW` / `SW_HIDE`):
  - Suppressed console windows on `taskkill` invocations in both `voice/speak_response.py` and `voice/voice_runtime.py`.
  - Removed the conflicting `DETACHED_PROCESS` flag from `spawn_worker()` in `voice/speak_response.py`, using `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW` with hidden `STARTUPINFO`.
  - Added hidden `STARTUPINFO` defense-in-depth alongside `CREATE_NO_WINDOW` on every per-sentence `ffplay` spawn in `voice/voice_playback.py`, preserving `en-US-AndrewNeural` at `-5%` (`0.95x`) and stop/cancellation semantics.
- Made `shell: false` explicit alongside `windowsHide: true` in `src/worker.ts` (`SubprocessRunner.run`) and added unit tests covering hidden spawn flags in both TypeScript and Python.
- Aligned `README.md` CLI usage, shortcut, and state-directory documentation and `AGENTS.md` layout notes.

## v1.2.0 — December 24, 2026

- Standardized the default speech rate to `-5%` (`0.95x`) on `en-US-AndrewNeural` consistently across the plugin manifest, worker, bundled scripts, audition tool, and Hub voice scripts.
- Reconciled the authoritative Hub voice pipeline up to full hardened parity and split `speak_response.py` into three global-free flat modules (`voice_runtime.py`, `voice_transcripts.py`, `voice_playback.py`) with single-pass reverse 64 KB tail transcript reading.
- Fixed five live Python defects: daemon-thread stdin piping with timed `wait()` to prevent `ffplay` pipe deadlocks on Windows Python 3.11–3.14, unified `PlaybackSession` with thread-safe `SIGINT`/`SIGTERM` handling, locked deduplication with fail-closed lock timeouts (including undeletable stale locks), transient payloads isolated inside the per-user state directory with 5-minute orphan cleanup, and intra-word underscores preserved as spoken spaces.
- Added `voice.py stop --json` as the single owner of locking, PID identity verification, and termination (surfacing `lock_timeout`, `still_running`, `kill_failed`, and `indeterminate` cleanly) and removed duplicated TypeScript OS/lock/PowerShell stop code.
- Locked state-directory precedence identically in TypeScript and Python (`NEM_VOICE_STATE_DIR` with `~` expansion always wins over external `voiceDir`, and external folders are not misclassified by unrelated parent manifests).
- Hardened the Orca worker lifecycle behind `VoicePluginController` with tracked disposables, async `deactivate()`, abort-safe test/stop cleanup (stopping `ffplay` on cancellation and deactivation), serialized coalescing settings sync and toggles, `statusBar.update` capability guard, and resilient activation.
- Extracted release packaging into `scripts/package_release.py`, added cross-OS (`ubuntu-latest` + `windows-latest`) private development CI (excluded from the public mirror along with `/scripts/test_*.py`), tightened `tsconfig.json`, and updated documentation.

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
