# 🎸 bandgit

[![CI](https://github.com/junnnnnw00/bandgit/actions/workflows/ci.yml/badge.svg)](https://github.com/junnnnnw00/bandgit/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/junnnnnw00/bandgit)](https://github.com/junnnnnw00/bandgit/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![macOS](https://img.shields.io/badge/macOS-Apple%20Silicon%20%7C%20Intel-blue.svg)](#install)

**Git-style version control, cloud lazy-fetch, lock collaboration, and visual/audio diff for macOS GarageBand (`.band`) projects.**

[🇰🇷 한국어 README 보기 (Korean)](README.ko.md) · [🔬 `ProjectData` Format Spec](docs/format.md) · [🤝 Contributing](CONTRIBUTING.md)

![bandgit demo](assets/demo.gif)

---

## Real-World Storage & Speed Benchmark

Measured on a real **1.24 GB** GarageBand 10.4.15 project (`meaningful_stone.band`, 9 tracks, 8× 165 MB WAV stems, 7m 38s) across **10 mix versions**:

| Method (10 Mix Versions) | Disk / Repo Usage | vs. Plain Copies | Incremental Save Speed | Track Mix Diff |
|---|---:|---:|---:|---|
| Plain `.band` folder copies (`v1..v10`) | **12.36 GB** | 1.0x | ~15–30 s copy | None |
| Git + Git LFS | **~12.4 GB** (+ LFS fees) | ~1.0x | Seconds–minutes | None |
| **`bandgit` local deduplicated store** | **0.98 GB** (**92.1% saved**) | **12.68x dedup** | **68.7 ms avg** | Volume, Pan, Mute, Plugins, EQ, Regions, LUFS |
| **`bandgit` GitHub metadata repo** | **432.4 KB** (all 10 commits!) | **29,000x smaller** | Instant `git push` | Full JSON history + locks |
| **`bandgit` after `prune-local` (cloud R2)** | **< 2 MB** local history cache | **Cloud-backed ($0 egress)** | On-demand lazy fetch | Full offline diff & log |

---

## Why `bandgit`?

GarageBand projects look like single files, but each `.band` package is a folder holding **gigabytes of immutable `.wav` audio stems** alongside a **~660 KB `ProjectData` binary** that changes every time you press `Cmd+S`.

- **Git / Git LFS** bloats rapidly on large binaries, hits LFS quotas, and can't tell you *what changed in your mix*.
- **iCloud Drive / Dropbox** syncs files, but has no real version history, branching, or safe rollback.
- **Splice Studio** shut down.

**`bandgit` solves all four problems at once:**

1. **Content-addressed deduplication (restic-style)** — Audio stems are chunked & hashed once. Saving 20 mix revisions of a 1.2 GB `.band` project adds only a few megabytes total, and incremental snapshots run in **< 100 ms**.
2. **Cloud storage + Lightweight lazy fetch** — Store heavy audio chunks in cheap S3-compatible storage (**Cloudflare R2** with $0 egress, AWS S3, Backblaze B2, MinIO) and tiny JSON commit metadata + locks in **GitHub**. Clone a 1.2 GB project with `--light` to download *only* the stems referenced by `MetaData.plist` (or `--no-audio` to inspect history instantly), and `prune-local` to free local disk space anytime.
3. **Human-readable Track Settings & Audio A/B Diff** — Read-only `ProjectData` parser decodes track names, fader volume (+ approx dB), pan (`L64..C..R63`), mute toggles, plugins & `.pst` presets, EQ/automation changes, and regions — plus ITU-R BS.1770-4 **LUFS**, **True Peak**, **3-band EQ energy**, and **stereo width** comparison on bounced audio!
4. **Effortless Auto-Snapshots, Safe Rollback & Native macOS GarageBand HUD** — Auto-snapshot every meaningful `Cmd+S` save (`bandgit watch` / macOS `launchd`), filter **All Saves** vs **★ Milestones**, roll back safely with automatic pre-restore backups (`bandgit undo`), or float the **native macOS GarageBand HUD** (`bandgit hud`) right alongside your GarageBand window!

---

## Install

### One-line install via Homebrew (macOS — verified!)

```bash
brew install junnnnnw00/tap/bandgit
```

### Or via `pipx`

```bash
pipx install "bandgit[all] @ git+https://github.com/junnnnnw00/bandgit.git"
```

### Or via `pip`

```bash
pip install "bandgit[all] @ git+https://github.com/junnnnnw00/bandgit.git"
```

> **Requirements:** macOS (tested on Apple Silicon, GarageBand 10.4.15), Python 3.10+. Optional `ffmpeg` (`brew install ffmpeg`) enables ITU-R BS.1770-4 LUFS & `.m4a` bounce analysis; Apple Command Line Tools (`swiftc`) enables the native macOS GarageBand Floating HUD.

---

## Quick Start (60 seconds)

```bash
# 1. Inspect tracks, faders, pan, and plugins of any .band package (read-only!)
bandgit inspect ~/Music/GarageBand/meaningful_stone.band

# 2. Initialize version control (creates sibling meaningful_stone.bandgit/, never modifies .band)
bandgit init ~/Music/GarageBand/meaningful_stone.band -m "Initial rough mix"

# 3. Make edits in GarageBand & hit Cmd+S — then see exact track diffs!
bandgit diff -p ~/Music/GarageBand/meaningful_stone.band

# 4. Save a milestone snapshot (optionally attach a bounce for A/B audio comparison)
bandgit snap -p ~/Music/GarageBand/meaningful_stone.band -m "Tamed drum bus" --bounce mix_v2.wav

# 5. View history (toggle --milestones to hide auto-saves)
bandgit log -p ~/Music/GarageBand/meaningful_stone.band

# 6. Instant safe rollback (automatically saves a safety backup first!)
bandgit undo -p ~/Music/GarageBand/meaningful_stone.band
# or restore any commit into a separate APFS clone without touching the live project:
bandgit restore HEAD~2 -p ~/Music/GarageBand/meaningful_stone.band --to preview.band
```

---

## Native macOS GarageBand Floating HUD & Web Diff UI

Want version control **right inside your GarageBand workspace**?

```bash
# Native macOS Floating HUD + Menu Bar companion + automatic Cmd+S snapshots!
bandgit hud ~/Music/GarageBand/meaningful_stone.band
```

- Floats cleanly at the edge of your GarageBand window and **automatically hides/reappears** when you switch apps (or pin it always-on-top from the 🎸 Menu Bar icon).
- Auto-snapshots every meaningful `Cmd+S` save with diff-generated messages.
- Includes one-click **Snapshot**, **All Saves / ★ Milestones** filter, **Visual Mixer Diff**, **Synchronized A/B Bounce Player** (`Space` play, `Tab` instant A↔B switch), **Safe Restore**, and **Lock/Unlock**.

Prefer a full browser window? Run:

```bash
bandgit web -p ~/Music/GarageBand/meaningful_stone.band
```

Or run auto-snapshots silently in the background via macOS `launchd`:

```bash
bandgit daemon install -p ~/Music/GarageBand/meaningful_stone.band
```

---

## Cloud Setup (Cloudflare R2 / S3 + GitHub)

`bandgit` keeps **heavy audio chunks** in S3-compatible object storage (Cloudflare R2 recommended for zero egress fees) and **tiny JSON commit metadata + collaboration locks** in a GitHub repository.

**Security guarantee:** Credentials are **never** written to `project.json` or any repo file. They are read strictly from **macOS Keychain** or environment variables.

```bash
# 1. Store your Cloudflare R2 / S3 credentials in macOS Keychain (one-time)
bandgit auth set-s3
# (Or export BANDGIT_S3_ACCESS_KEY_ID and BANDGIT_S3_SECRET_ACCESS_KEY)

# 2. Save global default R2 bucket so every future `bandgit init` & `bandgit hud` uses it automatically!
bandgit config set-default-remote \
  --s3-endpoint https://<account-id>.r2.cloudflarestorage.com \
  --s3-bucket garageband-chunks \
  --s3-region auto

# 3. For any project, just run `bandgit hud` (auto-inits with your R2 defaults!) or attach a GitHub metadata repo:
bandgit hud ~/Music/GarageBand/meaningful_stone.band
bandgit remote set -p ~/Music/GarageBand/meaningful_stone.band \
  --git-url https://github.com/<you>/meaningful-stone-meta.git

# 4. Push deduplicated chunks to R2 + commit metadata to GitHub, then free local cache!
bandgit push -p ~/Music/GarageBand/meaningful_stone.band
bandgit prune-local -p ~/Music/GarageBand/meaningful_stone.band
```

### Lightweight Collaborator Clone (Lazy Audio Fetch)

```bash
# Downloads ONLY the audio stems actually used by HEAD's MetaData.plist!
bandgit clone https://github.com/<you>/meaningful-stone-meta.git ~/Music/GarageBand/

# Or clone metadata-only (instant, <1 MB) to inspect diffs before downloading audio:
bandgit clone --no-audio https://github.com/<you>/meaningful-stone-meta.git ~/Music/GarageBand/
bandgit fetch-audio HEAD -p ~/Music/GarageBand/meaningful_stone.band
```

---

## Lock-Based Collaboration (No Binary Merges)

Binary DAW projects cannot be three-way merged safely. `bandgit` uses **exclusive locks** synced atomically via GitHub push concurrency, plus **branches** for parallel creative takes:

```bash
# Pull latest + acquire exclusive edit lock (fails cleanly if a teammate holds it)
bandgit checkout-lock -p ~/Music/GarageBand/meaningful_stone.band -m "Recording vocal doubles"

# Check who currently holds the lock
bandgit locks --pull -p ~/Music/GarageBand/meaningful_stone.band

# Snapshot + push chunks & metadata + release lock in one command
bandgit checkin -p ~/Music/GarageBand/meaningful_stone.band -m "Added chorus vocal doubles"

# Parallel takes via branches
bandgit branch alt-synth-bridge -c -p ~/Music/GarageBand/meaningful_stone.band
```

---

## Safety & Current Limitations

- **Byte-exact safety**: `ProjectData` parsing is strictly read-only. Even if a future GarageBand update changes binary offsets, snapshots and restores remain 100% byte-exact.
- **`Undo Data.nosync` excluded**: Ephemeral undo buffers are never committed.
- **Format coverage**: Tested on GarageBand 10.4.15 (`meaningful_stone.band` 1.2 GB). Audio track names, integer + 24-bit fader volume, pan, mute header flag, insert plugins & `.pst` presets, EQ/plugin parameter change detection, regions, and automation digests are decoded. Detailed per-band EQ frequency floats and MIDI note diffs are planned — contributions welcome via [docs/format.md](docs/format.md)!
- **GarageBand reload**: When restoring in-place while GarageBand has the project open, close and reopen the project in GarageBand (or restore to a clone with `--to preview.band`).

---

## License

MIT © 2026 Junwoo Hong
