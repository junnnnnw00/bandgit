# Contributing to `bandgit`

Thank you for helping build open-source version control for GarageBand & Logic Pro creators!

## Development Setup

```bash
git clone https://github.com/junnnnnw00/bandgit.git
cd bandgit
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[all,dev]"
pytest -v
```

## Safety Rules

1. **Never mutate original `.band` projects during experiments.** Always work on APFS copy-on-write clones (`cp -cR original.band test.band`).
2. **`ProjectData` parsing is strictly read-only.** Snapshots and restores must always remain byte-exact even if a newer GarageBand version changes binary offsets.
3. **Never commit secrets or real user credentials.** S3/R2 keys belong exclusively in macOS Keychain or environment variables.
4. **Always exclude `Undo Data.nosync`** from snapshots.

## High-Impact Areas to Contribute

- **Format Reverse Engineering (`docs/format.md`, `src/bandgit/parser/projectdata.py`)**:
  - Decoding individual EQ band frequency/gain floats, compressor ratio/threshold, MIDI/Drummer tracks, and per-track solo/mute flags across GarageBand & Logic Pro versions.
- **macOS HUD Enhancements (`src/bandgit/macos_hud/BandGitHUD.swift`)**:
  - Auto-detecting the active GarageBand document path via Accessibility/AppleScript, keyboard shortcuts, and Quick Look previews.
- **Cloud Backends**:
  - Multi-part / parallel chunk uploads for large initial pushes to Cloudflare R2 / S3.

## Submitting Pull Requests

- Run `pytest -v` before opening a PR.
- Add unit tests for new parser fields, cloud/lock edge cases, or CLI commands.
- Update `docs/format.md` when documenting newly decoded `ProjectData` offsets.
