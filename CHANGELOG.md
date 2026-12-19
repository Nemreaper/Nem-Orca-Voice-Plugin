# Changelog

## v1.1.2 — December 19, 2026

- Added `cover` metadata (`images/cover.png`) to `orca-plugin.json` matching the Orca plugin manifest schema.
- Added tag-triggered GitHub Release workflow (`.github/workflows/release.yml`) to validate the manifest version against the tag, package `Nem-Orca-Voice-Plugin-v<version>.zip` with runtime/public plugin files only, generate and verify `SHA256SUMS.txt`, and attach both assets to the GitHub Release.
- Removed the Addon Support Discord invite link from `README.md`.

## v1.1.1 — December 16, 2026

- Added MIT `LICENSE` file and `"license": "MIT"` in `orca-plugin.json` for the Orca plugin directory.

## v1.1.0 — December 16, 2026

- Bundled `voice/speak_response.py`, `voice/voice.py`, and `voice/voice_sample.py` in the plugin and defaulted an empty `voiceDir` setting to the bundled folder.
- Added `images/icon.png` and `images/cover.png` artwork and documented installation, requirements, and Stop hook setup in `README.md`.
