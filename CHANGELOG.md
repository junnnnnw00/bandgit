# Changelog

All notable changes to `bandgit` are documented here.

## [0.1.1] - 2026-12-15

### Added
- **Global Default R2/S3 Config**: `bandgit config set-default-remote` saves non-secret Cloudflare R2 / S3 settings in `~/.config/bandgit/config.json` so every new `bandgit init` inherits cloud storage automatically.
- **One-Command HUD Auto-Init**: `bandgit hud <project.band>` automatically initializes uninitialized `.band` projects (inheriting global R2 defaults) and opens the macOS Floating HUD immediately.
- **One-Click Cloud Sync & Prune in HUD/Web UI**: Added `☁️ Sync` button (`POST /api/sync`) to push chunks + metadata and free local audio cache right from the HUD, plus automatic R2 lazy-fetch when playing pruned bounces or restoring from the UI.

### Improved
- **~200x faster cloud `bandgit push`**: Uses a single S3 `ListObjectsV2` call instead of sequential per-chunk `HEAD` requests over WAN.

## [0.1.0] - 2026-12-15

### Added
- **Local VCS Engine**: `init`, `snapshot`/`snap`, `log` (with `--milestones` filter), `status`, `diff`, `inspect`, `restore` (byte-exact with automatic safety backup), `undo`, `branch`, `checkout`.
- **Content-Addressed Deduplication**: 4 MiB SHA-256 chunks with fast 32 KB compressibility probe, stat caching (<50 ms incremental snapshots on 1.2 GB `.band` packages), mtime preservation, and APFS copy-on-write (`cp -c`) reuse. Always excludes `Undo Data.nosync`.
- **Cloud Storage + Lazy Audio Fetch**: Pure-Python AWS SigV4 S3-compatible client (Cloudflare R2, AWS S3, Backblaze B2, MinIO) + local folder backend, paired with GitHub metadata sync. Supports `clone --light` / `--no-audio`, `fetch-audio`, and `prune-local`. Credentials stored strictly in macOS Keychain or environment variables.
- **Lock-Based Collaboration**: `lock`, `unlock`, `locks`, `checkout-lock`, and `checkin` using GitHub optimistic push concurrency (no binary merges).
- **`ProjectData` Binary Parser & Track Settings Diff**: Decodes GarageBand 10.4.15 user track names (`Envi`), integer + 24-bit high-res volume + dB, pan (`L64..C..R63`), mute state flag, plugins & `.pst` presets (`UCuA`), EQ parameter digests, audio regions (`AuRg`), and automation digests (`AuEv`).
- **Audio Bounce A/B Diff**: Attach `.wav`/`.m4a`/`.mp3` bounces with ITU-R BS.1770-4 Integrated LUFS, True Peak, 3-band EQ energy (Low/Mid/High), stereo width, phase correlation, and waveform peaks.
- **Auto-Snapshot Watcher & macOS `launchd` Daemon**: `bandgit watch` and `bandgit daemon install/uninstall` automatically snapshot meaningful `Cmd+S` saves with diff-generated messages.
- **Web Comparison UI & Native macOS GarageBand Floating HUD**: `bandgit web` and `bandgit hud` (native Swift AppKit + WKWebView menu bar + floating drawer that automatically follows GarageBand focus!).
