"""Auto-snapshot file watcher daemon & macOS launchd integration for GarageBand saves.

Watches `<project>.band/Alternatives/000/ProjectData` for modifications (Cmd+S in
GarageBand), debounces multi-file atomic saves (~1.5s), and creates lightweight
deduplicated auto-snapshots with smart diff-generated commit messages.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from .repo import BandRepo, Commit


def _projectdata_signature(band_path: Path) -> tuple[int, int] | None:
    pd = band_path / "Alternatives" / "000" / "ProjectData"
    try:
        st = pd.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def watch_repo(
    repo: BandRepo,
    debounce_seconds: float = 1.5,
    poll_interval: float = 0.75,
    ignore_ui_only: bool = True,
    auto_attach_bounce_dir: Path | None = None,
    on_snapshot: Callable[[Commit], None] | None = None,
    on_status: Callable[[str], None] | None = None,
) -> None:
    """Block and watch `.band` for GarageBand saves, auto-snapshotting on each save.

    Uses reliable mtime+size polling of `Alternatives/000/ProjectData` (which works
    even across macOS APFS atomic directory/file swaps that sometimes drop FSEvents
    inodes) with optional watchdog acceleration.
    """
    last_sig = _projectdata_signature(repo.band_path)
    last_bounce_mtime = _latest_bounce_mtime(auto_attach_bounce_dir, repo.config.project_name)
    pending_since: float | None = None
    pending_sig: tuple[int, int] | None = None

    if on_status:
        on_status(f"Watching {repo.band_path.name} (Cmd+S auto-snapshot active)")

    try:
        while True:
            time.sleep(poll_interval)
            sig = _projectdata_signature(repo.band_path)
            if sig is None:
                continue

            if sig != last_sig:
                if sig != pending_sig:
                    pending_sig = sig
                    pending_since = time.monotonic()
                elif pending_since is not None and (time.monotonic() - pending_since) >= debounce_seconds:
                    last_sig = sig
                    pending_since = None
                    pending_sig = None

                    # Check if a fresh bounce matching this project appeared recently
                    bounce_path: Path | None = None
                    if auto_attach_bounce_dir:
                        new_bounce, new_mt = _find_newer_bounce(
                            auto_attach_bounce_dir, repo.config.project_name, last_bounce_mtime
                        )
                        if new_bounce:
                            bounce_path = new_bounce
                            last_bounce_mtime = new_mt

                    try:
                        commit = repo.snapshot(
                            message="",
                            kind="auto",
                            bounce_path=bounce_path,
                            ignore_ui_only=ignore_ui_only,
                        )
                        if commit and on_snapshot:
                            on_snapshot(commit)
                    except Exception as exc:
                        if on_status:
                            on_status(f"Auto-snapshot skipped ({exc})")
    except KeyboardInterrupt:
        if on_status:
            on_status("Watcher stopped.")


def _latest_bounce_mtime(search_dir: Path | None, project_name: str) -> float:
    if not search_dir or not search_dir.is_dir():
        return 0.0
    best = 0.0
    for ext in ("*.wav", "*.m4a", "*.aif", "*.mp3"):
        for p in search_dir.glob(ext):
            if p.name.startswith(project_name):
                try:
                    best = max(best, p.stat().st_mtime)
                except OSError:
                    pass
    return best


def _find_newer_bounce(
    search_dir: Path, project_name: str, since_mtime: float
) -> tuple[Path | None, float]:
    best_path: Path | None = None
    best_mtime = since_mtime
    for ext in ("*.wav", "*.m4a", "*.aif", "*.mp3"):
        for p in search_dir.glob(ext):
            if p.name.startswith(project_name):
                try:
                    mt = p.stat().st_mtime
                    if mt > best_mtime:
                        best_mtime = mt
                        best_path = p
                except OSError:
                    pass
    return best_path, best_mtime


# ---- macOS launchd LaunchAgent generator ----

def launchd_label(project_name: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in project_name)
    return f"com.bandgit.watch.{safe}"


def launchd_plist_path(project_name: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{launchd_label(project_name)}.plist"


def build_launchd_plist(repo: BandRepo, debounce_seconds: float = 1.5) -> dict:
    """Return a macOS LaunchAgent plist dictionary for background auto-snapshots."""
    bandgit_bin = shutil.which("bandgit")
    if bandgit_bin:
        prog_args = [bandgit_bin, "watch", str(repo.band_path), "--debounce", str(debounce_seconds)]
    else:
        prog_args = [
            sys.executable,
            "-m",
            "bandgit.cli",
            "watch",
            str(repo.band_path),
            "--debounce",
            str(debounce_seconds),
        ]

    log_dir = repo.repo_dir / "state"
    log_dir.mkdir(parents=True, exist_ok=True)
    return {
        "Label": launchd_label(repo.config.project_name or repo.band_path.stem),
        "ProgramArguments": prog_args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(log_dir / "watch.log"),
        "StandardErrorPath": str(log_dir / "watch.err.log"),
        "ProcessType": "Background",
    }


def install_launchd_agent(repo: BandRepo, debounce_seconds: float = 1.5) -> Path:
    """Write and load a macOS LaunchAgent for automatic background snapshots."""
    plist_data = build_launchd_plist(repo, debounce_seconds=debounce_seconds)
    plist_path = launchd_plist_path(repo.config.project_name or repo.band_path.stem)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_bytes(plistlib.dumps(plist_data))
    if sys.platform == "darwin":
        subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True)
        subprocess.run(["launchctl", "load", "-w", str(plist_path)], capture_output=True)
    return plist_path


def uninstall_launchd_agent(repo: BandRepo) -> Path | None:
    plist_path = launchd_plist_path(repo.config.project_name or repo.band_path.stem)
    if not plist_path.is_file():
        return None
    if sys.platform == "darwin":
        subprocess.run(["launchctl", "unload", "-w", str(plist_path)], capture_output=True)
    plist_path.unlink(missing_ok=True)
    return plist_path
