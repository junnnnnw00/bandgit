"""CLI entrypoint for bandgit — Git-style version control for macOS GarageBand projects."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import click
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from . import __version__
from .cloud.credentials import (
    clear_s3_credentials_keychain,
    load_s3_credentials,
    save_s3_credentials_keychain,
)
from .cloud.sync import CloudSync
from .collab import LockError, LockManager
from .config import (
    RemoteConfig,
    clear_global_default_remote,
    global_config_path,
    load_global_default_remote,
    resolve_repo_and_band,
    save_global_default_remote,
)
from .parser.bundle import parse_bundle_metadata
from .parser.projectdata import parse_projectdata
from .repo import BandRepo
from .watch import install_launchd_agent, uninstall_launchd_agent, watch_repo
from .web.server import create_server, serve_web

console = Console()


def _fmt_bytes(n: int | float | None) -> str:
    if n is None:
        return "—"
    v = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(v) < 1024.0:
            return f"{v:.1f} {unit}" if unit != "B" else f"{int(v)} B"
        v /= 1024.0
    return f"{v:.1f} PB"


def _open_repo(project: str | None) -> BandRepo:
    try:
        repo_dir, band_path = resolve_repo_and_band(project)
        return BandRepo(repo_dir, band_path)
    except FileNotFoundError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1)


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, "-V", "--version")
def main() -> None:
    """bandgit — Git-style version control, cloud lazy-fetch & diff for GarageBand (.band)."""


# ---------------------------------------------------------------------------
# Local VCS: init, snapshot, log, status, diff, inspect, restore, undo, branch
# ---------------------------------------------------------------------------


@main.command("init")
@click.argument("band_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("-m", "--message", default="Initial snapshot", help="Initial snapshot message.")
@click.option("--bounce", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None, help="Attach an initial bounce audio file.")
@click.option("--no-initial-snapshot", is_flag=True, help="Initialize repo without taking the first snapshot.")
def cmd_init(band_path: Path, message: str, bounce: Path | None, no_initial_snapshot: bool) -> None:
    """Initialize version control for a GarageBand .band package."""
    try:
        repo, commit = BandRepo.init(
            band_path=band_path,
            initial_snapshot=not no_initial_snapshot,
            message=message,
            bounce_path=bounce,
        )
    except Exception as exc:
        console.print(f"[red]Init failed:[/red] {exc}")
        raise SystemExit(1)

    stats = repo.storage_stats()
    remote_line = (
        f"\nCloud   : [green]{repo.config.remote.storage_type}[/green] "
        f"({repo.config.remote.s3_bucket or repo.config.remote.local_storage_path}) [dim](inherited from global default)[/dim]"
        if repo.config.remote.storage_type
        else ""
    )
    console.print(
        Panel.fit(
            f"[bold green]Initialized bandgit repository[/bold green]\n"
            f"Project : [cyan]{repo.band_path}[/cyan]\n"
            f"Repo    : [dim]{repo.repo_dir}[/dim]"
            f"{remote_line}\n"
            + (
                f"Commit  : [yellow]{commit.id[:8]}[/yellow] — {commit.message}\n"
                f"Tracks  : {len(commit.project_state.tracks)} | "
                f"BPM: {commit.bundle_meta.bpm} | "
                f"Stored: {_fmt_bytes(stats['stored_bytes'])} (from {_fmt_bytes(stats['logical_bytes'])})"
                if commit
                else "No initial snapshot created."
            ),
            title="bandgit init",
            border_style="green",
        )
    )


@main.command("snapshot")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit (auto-detected if omitted).")
@click.option("-m", "--message", default="", help="Snapshot message (auto-generated from diff if omitted).")
@click.option("--auto", "is_auto", is_flag=True, help="Tag snapshot as an automatic save.")
@click.option("--bounce", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None, help="Attach a bounce audio file (WAV/M4A/MP3) for A/B comparison.")
@click.option("--allow-empty", is_flag=True, help="Create snapshot even if no files changed.")
def cmd_snapshot(
    project: str | None,
    message: str,
    is_auto: bool,
    bounce: Path | None,
    allow_empty: bool,
) -> None:
    """Take a deduplicated snapshot of the current GarageBand project."""
    repo = _open_repo(project)
    commit = repo.snapshot(
        message=message,
        kind="auto" if is_auto else "milestone",
        bounce_path=bounce,
        allow_empty=allow_empty,
    )
    if commit is None:
        console.print("[yellow]Nothing changed since HEAD.[/yellow] (Use --allow-empty to force.)")
        return

    console.print(f"[bold green]✓ Snapshot {commit.id[:8]}[/bold green] ([cyan]{commit.branch}[/cyan]): {commit.message}")
    for line in commit.diff_summary[:6]:
        console.print(f"  [dim]•[/dim] {line}")
    if commit.bounce and commit.bounce.metrics:
        m = commit.bounce.metrics
        console.print(
            f"  [magenta]🎧 Bounce:[/magenta] {commit.bounce.filename} "
            f"({m.integrated_lufs} LUFS, peak {m.true_peak_dbtp} dBTP, width {m.stereo_width})"
        )


# Short alias `bandgit snap`
main.add_command(cmd_snapshot, name="snap")


@main.command("log")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("-n", "--limit", default=20, help="Maximum commits to display.")
@click.option("--milestones", is_flag=True, help="Show milestone snapshots only (hide auto-saves).")
@click.option("--branch", "ref", default="HEAD", help="Branch or ref to inspect.")
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")
def cmd_log(project: str | None, limit: int, milestones: bool, ref: str, as_json: bool) -> None:
    """Show snapshot history with parsed mix diff summaries."""
    repo = _open_repo(project)
    commits = repo.log(ref=ref, limit=limit, milestones_only=milestones)
    if as_json:
        click.echo(json.dumps([c.to_dict() for c in commits], indent=2, ensure_ascii=False))
        return

    if not commits:
        console.print("[yellow]No snapshots yet.[/yellow]")
        return

    table = Table(title=f"Snapshot History ({repo.config.project_name})", box=box.ROUNDED)
    table.add_column("ID", style="yellow", no_wrap=True)
    table.add_column("Kind", style="dim", no_wrap=True)
    table.add_column("Date (UTC)", style="cyan", no_wrap=True)
    table.add_column("Branch", style="green", no_wrap=True)
    table.add_column("Message & Changes")

    for c in commits:
        badge = "★" if c.kind == "milestone" else ("⚠" if c.kind == "safety" else "·")
        bounce_icon = " 🎧" if c.bounce else ""
        detail = f"[bold]{c.message}[/bold]{bounce_icon}"
        if c.diff_summary:
            detail += "\n[dim]" + " | ".join(c.diff_summary[:3]) + "[/dim]"
        table.add_row(
            c.id[:8],
            f"{badge} {c.kind}",
            c.timestamp.replace("T", " ").replace("Z", ""),
            c.branch,
            detail,
        )
    console.print(table)


@main.command("status")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--pull-lock", is_flag=True, help="Pull latest remote metadata to refresh lock status.")
def cmd_status(project: str | None, pull_lock: bool) -> None:
    """Show branch, lock status, uncommitted track/file changes, and storage stats."""
    repo = _open_repo(project)
    branch = repo.current_branch() or "detached HEAD"
    head_id = repo.head_commit_id()
    wd = repo.working_diff()
    stats = repo.storage_stats()
    lock = LockManager(repo).current_lock(pull_first=pull_lock)

    lock_str = (
        f"[bold yellow]LOCKED by {lock.owner}[/bold yellow] on {lock.host} "
        f"(branch: {lock.branch}, since {lock.acquired_at})"
        + (f" — {lock.message}" if lock.message else "")
        if lock
        else "[green]Unlocked[/green]"
    )

    console.print(
        Panel.fit(
            f"Project : [bold]{repo.config.project_name}[/bold] ([dim]{repo.band_path}[/dim])\n"
            f"Branch  : [cyan]{branch}[/cyan] @ [yellow]{head_id[:8] if head_id else '(none)'}[/yellow]\n"
            f"Lock    : {lock_str}\n"
            f"Storage : {_fmt_bytes(stats['stored_bytes'])} stored / {_fmt_bytes(stats['logical_bytes'])} logical "
            f"([green]{stats['dedup_ratio']}x dedup[/green], {stats['commits']} snapshots, "
            f"{stats['missing_local_chunks']} chunks cloud-only)",
            title="bandgit status",
        )
    )

    if not wd.has_changes:
        console.print("[green]✓ Working .band package matches HEAD.[/green]")
    else:
        console.print("[bold yellow]Uncommitted changes in working .band:[/bold yellow]")
        for line in wd.summary_lines():
            console.print(f"  [yellow]•[/yellow] {line}")


@main.command("diff")
@click.argument("ref_a", required=False, default=None)
@click.argument("ref_b", required=False, default=None)
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--files", "show_files", is_flag=True, help="Include full file-level diff table.")
@click.option("--json", "as_json", is_flag=True, help="Output JSON.")
def cmd_diff(
    ref_a: str | None,
    ref_b: str | None,
    project: str | None,
    show_files: bool,
    as_json: bool,
) -> None:
    """Compare two snapshots (or HEAD vs current working .band).

    Examples:\n
      bandgit diff                  # HEAD vs working .band\n
      bandgit diff HEAD~1 HEAD      # last change\n
      bandgit diff a1b2c3d4 e5f6g7h8
    """
    repo = _open_repo(project)
    res = repo.diff(ref_a, ref_b)

    if as_json:
        click.echo(json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return

    console.print(f"[bold]Diff:[/bold] [cyan]{res.from_label}[/cyan] → [green]{res.to_label}[/green]")
    if not res.has_changes and not res.audio_diff:
        console.print("[green]✓ No differences.[/green]")
        return

    if res.metadata_changes:
        console.print("\n[bold underline]Project Metadata[/bold underline]")
        for mc in res.metadata_changes:
            console.print(f"  {mc.field}: [red]{mc.old_value}[/red] → [green]{mc.new_value}[/green]")

    if res.global_changes:
        console.print("\n[bold underline]Global / Mute State[/bold underline]")
        for gc in res.global_changes:
            console.print(f"  [yellow]⚡[/yellow] {gc}")

    if res.track_changes:
        t = Table(title="Track & Mixer Settings Diff", box=box.SIMPLE_HEAVY)
        t.add_column("Track", style="bold")
        t.add_column("Channel", style="dim")
        t.add_column("Status")
        t.add_column("Changes")
        for tc in res.track_changes:
            t.add_row(tc.track_name, tc.channel_id, tc.status, "\n".join(tc.changes))
        console.print(t)

    if res.region_changes:
        console.print("\n[bold underline]Audio Regions[/bold underline]")
        for rc in res.region_changes:
            console.print(f"  [{rc.status}] {rc.region_name} {rc.detail}")

    if res.audio_diff:
        ad = res.audio_diff
        at = Table(title="Audio Bounce A/B Metrics", box=box.SIMPLE_HEAVY)
        at.add_column("Metric")
        at.add_column("A (Before)", justify="right")
        at.add_column("B (After)", justify="right")
        at.add_column("Delta", justify="right", style="yellow")
        for label, key, unit in [
            ("Integrated LUFS", "integrated_lufs", "LUFS"),
            ("True Peak", "true_peak_dbtp", "dBTP"),
            ("Low (20-250 Hz)", "band_low_db", "dB"),
            ("Mid (250-4k Hz)", "band_mid_db", "dB"),
            ("High (4k-20k Hz)", "band_high_db", "dB"),
            ("Stereo Width", "stereo_width", ""),
            ("Phase Correlation", "phase_correlation", ""),
        ]:
            va = ad["a"].get(key)
            vb = ad["b"].get(key)
            dv = ad["deltas"].get(key)
            dstr = f"{dv:+.2f} {unit}".strip() if dv is not None else "—"
            at.add_row(label, str(va), str(vb), dstr)
        console.print(at)

    if show_files or (not res.track_changes and not res.metadata_changes and not res.global_changes):
        ft = Table(title="File Diff", box=box.SIMPLE)
        ft.add_column("Status")
        ft.add_column("Category", style="dim")
        ft.add_column("Path")
        ft.add_column("Size", justify="right")
        for fc in res.file_changes:
            color = {"added": "green", "removed": "red", "modified": "yellow"}.get(fc.status, "white")
            sz = f"{_fmt_bytes(fc.old_size)} → {_fmt_bytes(fc.new_size)}" if fc.status == "modified" else _fmt_bytes(fc.new_size or fc.old_size)
            ft.add_row(f"[{color}]{fc.status}[/{color}]", fc.category, fc.path, sz)
        console.print(ft)


@main.command("inspect")
@click.argument("band_or_ref", required=False, default=None)
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--json", "as_json", is_flag=True, help="Output JSON.")
def cmd_inspect(band_or_ref: str | None, project: str | None, as_json: bool) -> None:
    """Inspect tracks, volume/pan/dB, plugins, EQ, and regions of a .band package or commit."""
    if band_or_ref and Path(band_or_ref).expanduser().suffix == ".band":
        bp = Path(band_or_ref).expanduser().resolve()
        meta = parse_bundle_metadata(bp)
        pd_bytes = (bp / "Alternatives" / "000" / "ProjectData").read_bytes()
        pd = parse_projectdata(pd_bytes)
        title = bp.name
    else:
        repo = _open_repo(project)
        c = repo.get_commit(band_or_ref or "HEAD")
        meta = c.bundle_meta
        pd = c.project_state
        title = f"{repo.config.project_name} @ {c.id[:8]}"

    if as_json:
        click.echo(json.dumps({"metadata": meta.to_dict(), "project_data": pd.to_dict()}, indent=2, ensure_ascii=False))
        return

    console.print(
        Panel.fit(
            f"[bold]{title}[/bold] ({meta.garageband_version})\n"
            f"BPM: [cyan]{meta.bpm}[/cyan] | Key: [cyan]{meta.song_key} {meta.song_gender_key}[/cyan] | "
            f"SR: {meta.sample_rate} Hz | Tracks: {len(pd.tracks)} | Regions: {len(pd.regions)} | "
            f"Audio Files: {len(meta.audio_files)}",
            title="bandgit inspect",
        )
    )

    t = Table(title="Parsed Mixer Tracks", box=box.ROUNDED)
    t.add_column("#", style="dim", justify="right")
    t.add_column("Track Name", style="bold")
    t.add_column("Channel", style="dim")
    t.add_column("Vol", justify="right")
    t.add_column("Approx dB", justify="right", style="cyan")
    t.add_column("Pan", justify="center")
    t.add_column("Plugins / Presets")

    for tr in pd.tracks:
        db_s = f"{tr.volume_db:+.1f} dB" if tr.volume_db is not None else "-∞ dB"
        plug_s = ", ".join(
            f"{p.name}" + (f" ({p.preset})" if p.preset else "")
            for p in tr.plugins
        )
        t.add_row(str(tr.channel_index), tr.name, tr.channel_id, str(tr.volume), db_s, tr.pan_display, plug_s or "—")
    console.print(t)


@main.command("restore")
@click.argument("ref")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--to", "target_band", type=click.Path(path_type=Path), default=None, help="Restore into a separate .band clone instead of overwriting in-place.")
@click.option("--light", is_flag=True, help="Lazy mode: restore only audio stems listed in MetaData.plist.")
@click.option("--no-audio", is_flag=True, help="Restore metadata & ProjectData only (skip large audio stems).")
@click.option("--no-backup", is_flag=True, help="Skip automatic safety backup of uncommitted changes.")
def cmd_restore(
    ref: str,
    project: str | None,
    target_band: Path | None,
    light: bool,
    no_audio: bool,
    no_backup: bool,
) -> None:
    """Restore a snapshot byte-for-byte (auto-saves a safety backup first)."""
    repo = _open_repo(project)
    if target_band is None and repo.is_garageband_open():
        console.print(
            "[yellow]Notice:[/yellow] GarageBand is currently running. Close & reopen the project "
            "(or use `--to preview.band`) so GarageBand reloads the restored files."
        )

    sync = CloudSync(repo)

    def _fetch(cid: str) -> None:
        sync.fetch_chunks([cid])

    res = repo.restore(
        ref=ref,
        target_band=target_band,
        light=light,
        no_audio=no_audio,
        safety_backup=not no_backup,
        fetch_missing=_fetch if repo.config.remote.storage_type else None,
    )
    console.print(
        f"[bold green]✓ Restored {res['commit_id'][:8]}[/bold green] → [cyan]{res['target']}[/cyan] "
        f"({res['restored_files']} files"
        + (f", {res['skipped_audio']} audio skipped" if res["skipped_audio"] else "")
        + ")"
    )
    if res["backup_commit_id"]:
        console.print(
            f"  [dim]Safety backup saved automatically at {res['backup_commit_id'][:8]}[/dim]"
        )


@main.command("undo")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--steps", default=1, help="Number of snapshots to step back.")
def cmd_undo(project: str | None, steps: int) -> None:
    """Quickly roll back to the previous snapshot (HEAD~1) with automatic safety backup."""
    repo = _open_repo(project)
    target_ref = f"HEAD~{steps}"
    res = repo.restore(target_ref, safety_backup=True)
    console.print(
        f"[bold green]↩ Rolled back {steps} step(s)[/bold green] → [yellow]{res['commit_id'][:8]}[/yellow] "
        + (f"(previous state safely backed up at {res['backup_commit_id'][:8]})" if res["backup_commit_id"] else "")
    )


@main.command("branch")
@click.argument("name", required=False, default=None)
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("-c", "--switch", is_flag=True, help="Switch to the newly created branch.")
@click.option("-d", "--delete", "delete_name", default=None, help="Delete a branch.")
def cmd_branch(name: str | None, project: str | None, switch: bool, delete_name: str | None) -> None:
    """List, create, or delete branches (no binary merges — branches are clean parallel takes)."""
    repo = _open_repo(project)
    if delete_name:
        repo.delete_branch(delete_name)
        console.print(f"[yellow]Deleted branch '{delete_name}'[/yellow]")
        return
    if name:
        cid = repo.create_branch(name, switch=switch)
        console.print(f"[green]Created branch '{name}'[/green] at {cid[:8]}" + (" (switched)" if switch else ""))
        return

    cur = repo.current_branch()
    for bname, cid in repo.list_branches().items():
        mark = "[bold green]*[/bold green]" if bname == cur else " "
        console.print(f" {mark} [cyan]{bname}[/cyan]  [yellow]{cid[:8] if cid else '(empty)'}[/yellow]")


@main.command("checkout")
@click.argument("ref")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--light", is_flag=True, help="Lazy-fetch only required audio stems.")
def cmd_checkout(ref: str, project: str | None, light: bool) -> None:
    """Switch to a branch or commit and restore its `.band` state."""
    repo = _open_repo(project)
    sync = CloudSync(repo)
    res = repo.restore(
        ref=ref,
        light=light,
        safety_backup=True,
        switch_branch=True,
        fetch_missing=(lambda cid: sync.fetch_chunks([cid])) if repo.config.remote.storage_type else None,
    )
    console.print(f"[bold green]Switched to {ref}[/bold green] ({res['commit_id'][:8]})")


@main.command("bounce")
@click.argument("audio_file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--ref", default="HEAD", help="Commit to attach the bounce to (default: HEAD).")
def cmd_bounce(audio_file: Path, project: str | None, ref: str) -> None:
    """Attach a bounced audio file (WAV/M4A/MP3) to a snapshot for A/B comparison & LUFS metrics."""
    repo = _open_repo(project)
    c = repo.attach_bounce(ref, audio_file)
    m = c.bounce.metrics if c.bounce else None
    console.print(f"[bold green]🎧 Attached bounce[/bold green] '{audio_file.name}' to [yellow]{c.id[:8]}[/yellow]")
    if m:
        console.print(
            f"  Duration: {m.duration_s}s | LUFS: {m.integrated_lufs} | True Peak: {m.true_peak_dbtp} dBTP | "
            f"Bands L/M/H: {m.band_low_db}/{m.band_mid_db}/{m.band_high_db} dB | Stereo Width: {m.stereo_width}"
        )


# ---------------------------------------------------------------------------
# Cloud & Auth: auth, remote, push, pull, clone, fetch-audio, prune-local
# ---------------------------------------------------------------------------


@main.group("config")
def grp_config() -> None:
    """Manage user-global default settings (~/.config/bandgit/config.json, no secrets)."""


@grp_config.command("set-default-remote")
@click.option("--s3-endpoint", default=None, help="Default S3/Cloudflare R2 endpoint URL.")
@click.option("--s3-bucket", default=None, help="Default S3/R2 bucket name.")
@click.option("--s3-region", default="auto", help="Default S3 region (default: auto).")
@click.option("--s3-prefix", default="chunks", help="Default object prefix (default: chunks).")
@click.option("--local-storage", type=click.Path(path_type=Path), default=None, help="Default local folder chunk store.")
def cmd_config_set_default_remote(
    s3_endpoint: str | None,
    s3_bucket: str | None,
    s3_region: str,
    s3_prefix: str,
    local_storage: Path | None,
) -> None:
    """Set global default R2/S3 chunk storage so every `bandgit init` uses it automatically."""
    remote = load_global_default_remote()
    if local_storage is not None:
        remote.storage_type = "local"
        remote.local_storage_path = str(local_storage.expanduser().resolve())
        remote.s3_prefix = s3_prefix
    else:
        if not s3_endpoint or not s3_bucket:
            console.print("[red]Error:[/red] Provide --s3-endpoint and --s3-bucket (or --local-storage).")
            raise SystemExit(1)
        remote.storage_type = "s3"
        remote.s3_endpoint = s3_endpoint.strip()
        remote.s3_bucket = s3_bucket.strip()
        remote.s3_region = s3_region.strip() or "auto"
        remote.s3_prefix = s3_prefix.strip() or "chunks"

    p = save_global_default_remote(remote)
    console.print(f"[green]✓ Saved global default remote to {p}[/green]")
    console.print_json(json.dumps(remote.to_dict(), indent=2))


@grp_config.command("show")
def cmd_config_show() -> None:
    """Display global default settings."""
    remote = load_global_default_remote()
    console.print(f"[dim]Config path: {global_config_path()}[/dim]")
    console.print_json(json.dumps(remote.to_dict(), indent=2))


@grp_config.command("clear-default-remote")
def cmd_config_clear_default_remote() -> None:
    """Clear saved global default remote settings."""
    clear_global_default_remote()
    console.print("[yellow]Cleared global default remote settings.[/yellow]")


@main.group("auth")
def grp_auth() -> None:
    """Manage S3/Cloudflare R2 credentials securely in macOS Keychain (never in repo)."""


@grp_auth.command("set-s3")
@click.option("--access-key-id", prompt=True, help="S3/R2 Access Key ID.")
@click.option("--secret-access-key", prompt=True, hide_input=True, help="S3/R2 Secret Access Key.")
def cmd_auth_set_s3(access_key_id: str, secret_access_key: str) -> None:
    """Save S3/R2 credentials into macOS Keychain."""
    save_s3_credentials_keychain(access_key_id, secret_access_key)
    console.print("[green]✓ Credentials saved securely in macOS Keychain (service: bandgit.s3).[/green]")


@grp_auth.command("status")
def cmd_auth_status() -> None:
    """Show where S3/R2 credentials are resolved from (redacted)."""
    creds = load_s3_credentials()
    if creds:
        masked = creds.access_key_id[:4] + "…" + creds.access_key_id[-2:] if len(creds.access_key_id) > 6 else "***"
        console.print(f"[green]✓ S3/R2 credentials available[/green] (source: [cyan]{creds.source}[/cyan], key: {masked})")
    else:
        console.print("[yellow]No S3/R2 credentials found.[/yellow] Run `bandgit auth set-s3` or set BANDGIT_S3_ACCESS_KEY_ID / BANDGIT_S3_SECRET_ACCESS_KEY.")


@grp_auth.command("clear")
def cmd_auth_clear() -> None:
    """Remove saved S3/R2 credentials from macOS Keychain."""
    clear_s3_credentials_keychain()
    console.print("[yellow]Cleared S3/R2 credentials from Keychain.[/yellow]")


@main.group("remote")
def grp_remote() -> None:
    """Configure GitHub metadata repo & S3/R2 (or local folder) audio chunk storage."""


@grp_remote.command("set")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--git-url", default=None, help="GitHub repository URL for lightweight JSON metadata & locks.")
@click.option("--git-branch", default=None, help="Git branch name (default: main).")
@click.option("--s3-endpoint", default=None, help="S3/Cloudflare R2 endpoint URL (e.g. https://<acct>.r2.cloudflarestorage.com).")
@click.option("--s3-bucket", default=None, help="S3/R2 bucket name.")
@click.option("--s3-region", default=None, help="S3 region (default: auto for R2).")
@click.option("--s3-prefix", default=None, help="Object key prefix (default: chunks).")
@click.option("--local-storage", type=click.Path(path_type=Path), default=None, help="Use a local folder/NAS as chunk storage backend.")
def cmd_remote_set(
    project: str | None,
    git_url: str | None,
    git_branch: str | None,
    s3_endpoint: str | None,
    s3_bucket: str | None,
    s3_region: str | None,
    s3_prefix: str | None,
    local_storage: Path | None,
) -> None:
    """Attach cloud remotes (never writes secrets to project.json)."""
    repo = _open_repo(project)
    r = CloudSync(repo).configure_remote(
        git_url=git_url,
        git_branch=git_branch,
        s3_endpoint=s3_endpoint,
        s3_bucket=s3_bucket,
        s3_region=s3_region,
        s3_prefix=s3_prefix,
        local_storage=local_storage,
    )
    console.print("[green]✓ Remote configuration updated:[/green]")
    console.print_json(json.dumps(r.to_dict(), indent=2))


@grp_remote.command("show")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
def cmd_remote_show(project: str | None) -> None:
    """Display current remote configuration."""
    repo = _open_repo(project)
    console.print_json(json.dumps(repo.config.remote.to_dict(), indent=2))


@main.command("push")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
def cmd_push(project: str | None) -> None:
    """Upload deduplicated audio chunks to S3/R2 and push metadata to GitHub."""
    repo = _open_repo(project)
    res = CloudSync(repo).push()
    console.print(
        f"[bold green]✓ Push complete:[/bold green] "
        f"{res['uploaded_chunks']} chunks uploaded ({_fmt_bytes(res['uploaded_bytes'])}), "
        f"{res['skipped_chunks']} already in cloud, "
        f"metadata pushed: {res['meta_pushed']}"
    )


@main.command("pull")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--fetch-audio", is_flag=True, help="Also lazy-fetch required audio stems for HEAD.")
@click.option("--restore", "restore_working", is_flag=True, help="Update working .band after pulling.")
@click.option("--full", is_flag=True, help="Download all audio including unused stems.")
def cmd_pull(project: str | None, fetch_audio: bool, restore_working: bool, full: bool) -> None:
    """Pull latest snapshot metadata from GitHub (lightweight by default)."""
    repo = _open_repo(project)
    res = CloudSync(repo).pull(
        fetch_audio=fetch_audio,
        restore_working=restore_working,
        light=not full,
    )
    console.print(
        f"[bold green]✓ Pull complete:[/bold green] HEAD={res['head'][:8] if res['head'] else 'none'}, "
        f"downloaded {res['downloaded_chunks']} chunks ({_fmt_bytes(res['downloaded_bytes'])})"
    )


@main.command("clone")
@click.argument("git_url")
@click.argument("dest_dir", type=click.Path(path_type=Path), default=Path("."))
@click.option("--full", is_flag=True, help="Download all audio stems including unused ones.")
@click.option("--no-audio", is_flag=True, help="Metadata & ProjectData only (instant lightweight clone).")
@click.option("--branch", default="main", help="Git branch to clone.")
def cmd_clone(git_url: str, dest_dir: Path, full: bool, no_audio: bool, branch: str) -> None:
    """Clone a GarageBand project from GitHub + lazy-fetch only required audio from S3/R2."""
    repo, info = CloudSync.clone_from_remote(
        git_url=git_url,
        dest_dir=dest_dir,
        light=not full,
        no_audio=no_audio,
        branch=branch,
    )
    console.print(
        f"[bold green]✓ Cloned {repo.config.project_name}[/bold green] → [cyan]{repo.band_path}[/cyan]\n"
        f"  Files materialized: {info.get('restored_files', 0)} "
        f"(audio skipped: {info.get('skipped_audio', 0)})"
    )


@main.command("fetch-audio")
@click.argument("ref", default="HEAD")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--all", "fetch_all", is_flag=True, help="Download unused audio files too.")
def cmd_fetch_audio(ref: str, project: str | None, fetch_all: bool) -> None:
    """Lazy-fetch missing audio stems for a commit from cloud storage."""
    repo = _open_repo(project)
    res = CloudSync(repo).fetch_commit_audio(ref=ref, required_only=not fetch_all)
    console.print(
        f"[green]✓ Fetched {res['downloaded_chunks']} chunks[/green] "
        f"({_fmt_bytes(res['downloaded_bytes'])}) for {res['commit_id'][:8]}"
    )


@main.command("prune-local")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--keep-head", is_flag=True, help="Keep HEAD's required audio stems cached locally.")
def cmd_prune_local(project: str | None, keep_head: bool) -> None:
    """Free local disk space by removing audio chunks already verified in cloud storage."""
    repo = _open_repo(project)
    res = CloudSync(repo).prune_local_audio(keep_head=keep_head)
    console.print(
        f"[green]✓ Pruned {res['removed_chunks']} local audio chunks[/green] "
        f"(freed [bold]{_fmt_bytes(res['freed_bytes'])}[/bold]; metadata & ProjectData kept locally)"
    )


# ---------------------------------------------------------------------------
# Lock-based collaboration: lock, unlock, locks, checkout-lock, checkin
# ---------------------------------------------------------------------------


@main.command("lock")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("-m", "--message", default="", help="Note for teammates (e.g. 'Mixing drum bus').")
@click.option("--ttl", default=24.0, help="Lock expiration in hours (default: 24).")
@click.option("--force", is_flag=True, help="Override an existing lock.")
def cmd_lock(project: str | None, message: str, ttl: float, force: bool) -> None:
    """Acquire exclusive edit lock for this GarageBand project (no binary merges)."""
    repo = _open_repo(project)
    try:
        info = LockManager(repo).acquire(message=message, ttl_hours=ttl, force=force)
    except LockError as exc:
        console.print(f"[bold red]Lock blocked:[/bold red] {exc}")
        raise SystemExit(1)
    console.print(
        f"[bold green]🔒 Lock acquired[/bold green] by [cyan]{info.owner}[/cyan] "
        f"(branch: {info.branch}, expires: {info.expires_at})"
    )


@main.command("unlock")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--force", is_flag=True, help="Force-release another collaborator's lock.")
def cmd_unlock(project: str | None, force: bool) -> None:
    """Release the active project lock."""
    repo = _open_repo(project)
    try:
        prev = LockManager(repo).release(force=force)
    except LockError as exc:
        console.print(f"[bold red]Unlock failed:[/bold red] {exc}")
        raise SystemExit(1)
    if prev:
        console.print(f"[green]🔓 Released lock[/green] (was held by {prev.owner}).")
    else:
        console.print("[dim]Project was not locked.[/dim]")


@main.command("locks")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--pull", is_flag=True, help="Sync with GitHub remote first.")
def cmd_locks(project: str | None, pull: bool) -> None:
    """Show who currently holds the project lock."""
    repo = _open_repo(project)
    info = LockManager(repo).current_lock(pull_first=pull)
    if not info:
        console.print("[green]🔓 No active lock — project is available.[/green]")
        return
    status = "[red]EXPIRED[/red]" if info.is_expired() else "[yellow]ACTIVE[/yellow]"
    console.print(
        Panel.fit(
            f"Status   : {status}\n"
            f"Owner    : [bold]{info.owner}[/bold] ({info.host})\n"
            f"Branch   : [cyan]{info.branch}[/cyan]\n"
            f"Acquired : {info.acquired_at}\n"
            f"Expires  : {info.expires_at or 'never'}\n"
            f"Note     : {info.message or '—'}",
            title="Project Lock",
        )
    )


@main.command("checkout-lock")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("-m", "--message", default="", help="Lock note.")
@click.option("--full", is_flag=True, help="Fetch unused audio files as well.")
def cmd_checkout_lock(project: str | None, message: str, full: bool) -> None:
    """Pull latest version (lazy-fetch audio) and acquire exclusive edit lock."""
    repo = _open_repo(project)
    try:
        res = LockManager(repo).checkout_lock(message=message, light=not full)
    except LockError as exc:
        console.print(f"[bold red]Checkout blocked:[/bold red] {exc}")
        raise SystemExit(1)
    console.print(
        f"[bold green]🔒 Checked out & locked[/bold green] by [cyan]{res['lock'].owner}[/cyan]. "
        "Ready to edit in GarageBand!"
    )


@main.command("checkin")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("-m", "--message", default="", help="Snapshot message.")
@click.option("--bounce", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None, help="Attach a bounce audio file.")
@click.option("--keep-lock", is_flag=True, help="Keep holding the lock after pushing.")
def cmd_checkin(project: str | None, message: str, bounce: Path | None, keep_lock: bool) -> None:
    """Snapshot, push chunks + metadata to cloud, and release edit lock."""
    repo = _open_repo(project)
    try:
        res = LockManager(repo).checkin(
            message=message,
            bounce_path=bounce,
            keep_lock=keep_lock,
        )
    except LockError as exc:
        console.print(f"[bold red]Check-in blocked:[/bold red] {exc}")
        raise SystemExit(1)
    c = res["commit"]
    console.print(
        f"[bold green]✓ Checked in[/bold green]"
        + (f" ({c.id[:8]}: {c.message})" if c else " (no new changes)")
        + (" — lock kept" if keep_lock else " — 🔓 lock released")
    )


# ---------------------------------------------------------------------------
# Auto-snapshot watcher, launchd daemon, Web UI, and macOS GarageBand Floating HUD
# ---------------------------------------------------------------------------


@main.command("watch")
@click.argument("band_path", required=False, default=None)
@click.option("--debounce", default=1.5, help="Seconds to wait after Cmd+S before snapshotting.")
@click.option("--include-ui-only", is_flag=True, help="Also snapshot UI-only saves (zoom/window changes).")
@click.option("--bounce-dir", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None, help="Directory to watch for newly bounced WAV/M4A files to auto-attach.")
def cmd_watch(
    band_path: str | None,
    debounce: float,
    include_ui_only: bool,
    bounce_dir: Path | None,
) -> None:
    """Auto-snapshot every time you save (Cmd+S) in GarageBand."""
    repo = _open_repo(band_path)
    watch_repo(
        repo,
        debounce_seconds=debounce,
        ignore_ui_only=not include_ui_only,
        auto_attach_bounce_dir=bounce_dir or repo.band_path.parent,
        on_snapshot=lambda c: console.print(
            f"[green]📸 Auto-snapshot {c.id[:8]}[/green] ({c.timestamp}) — {c.message}"
        ),
        on_status=lambda msg: console.print(f"[cyan]{msg}[/cyan]"),
    )


@main.group("daemon")
def grp_daemon() -> None:
    """Install/uninstall macOS launchd background auto-snapshot agent."""


@grp_daemon.command("install")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--debounce", default=1.5, help="Save debounce in seconds.")
def cmd_daemon_install(project: str | None, debounce: float) -> None:
    """Install and start a macOS LaunchAgent that auto-snapshots on GarageBand saves."""
    repo = _open_repo(project)
    p = install_launchd_agent(repo, debounce_seconds=debounce)
    console.print(f"[green]✓ Installed macOS LaunchAgent:[/green] {p}")


@grp_daemon.command("uninstall")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
def cmd_daemon_uninstall(project: str | None) -> None:
    """Unload and remove the macOS LaunchAgent for this project."""
    repo = _open_repo(project)
    p = uninstall_launchd_agent(repo)
    if p:
        console.print(f"[yellow]Removed LaunchAgent:[/yellow] {p}")
    else:
        console.print("[dim]No LaunchAgent installed for this project.[/dim]")


@main.command("web")
@click.option("-p", "--project", default=None, help="Path to .band or .bandgit.")
@click.option("--port", default=8765, help="Local HTTP port.")
@click.option("--no-open", is_flag=True, help="Do not auto-open the browser.")
def cmd_web(project: str | None, port: int, no_open: bool) -> None:
    """Launch the local visual diff & synchronized A/B bounce comparison web page."""
    repo = _open_repo(project)
    serve_web(repo, port=port, open_browser=not no_open)


@main.command("hud")
@click.argument("band_path", required=False, default=None)
@click.option("--port", default=0, help="Local API port (0 = auto-pick).")
@click.option("--no-watch", is_flag=True, help="Disable auto-snapshot watcher while HUD is open.")
@click.option("--no-auto-init", is_flag=True, help="Do not auto-initialize an uninitialized .band package.")
def cmd_hud(band_path: str | None, port: int, no_watch: bool, no_auto_init: bool) -> None:
    """Launch the native macOS Floating HUD + Menu Bar companion over GarageBand!

    If given a `.band` package that hasn't been initialized yet, automatically
    initializes it (inheriting your global R2 default remote) before opening the HUD.
    """
    if sys.platform != "darwin":
        console.print("[red]Error:[/red] The GarageBand Floating HUD is macOS-only. Use `bandgit web` instead.")
        raise SystemExit(1)

    try:
        repo_dir, bp = resolve_repo_and_band(band_path)
        repo = BandRepo(repo_dir, bp)
    except FileNotFoundError:
        if not no_auto_init and band_path and Path(band_path).expanduser().suffix == ".band" and Path(band_path).expanduser().is_dir():
            console.print(f"[cyan]Auto-initializing bandgit for {Path(band_path).name}…[/cyan]")
            repo, c = BandRepo.init(Path(band_path).expanduser().resolve(), message="Initial snapshot")
            if c:
                console.print(f"[green]✓ Initialized ({c.id[:8]})[/green]")
        else:
            repo = _open_repo(band_path)
    hud_bin = _ensure_macos_hud_binary()

    server = create_server(repo, host="127.0.0.1", port=port)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/?hud=1"

    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    if not no_watch:
        w_thread = threading.Thread(
            target=watch_repo,
            kwargs={
                "repo": repo,
                "ignore_ui_only": True,
                "auto_attach_bounce_dir": repo.band_path.parent,
                "on_snapshot": lambda c: console.print(
                    f"[green]📸 Auto-snapshot {c.id[:8]}[/green] — {c.message}"
                ),
            },
            daemon=True,
        )
        w_thread.start()

    console.print(
        f"[bold green]🎸 Launching GarageBand Floating HUD[/bold green] for [cyan]{repo.config.project_name}[/cyan]\n"
        f"  API/Web: {url}  (Look for 🎸 in your macOS Menu Bar or GarageBand side drawer!)"
    )
    try:
        subprocess.run([str(hud_bin), url, repo.config.project_name], check=False)
    finally:
        server.shutdown()
        server.server_close()


def _ensure_macos_hud_binary() -> Path:
    """Compile macos/BandGitHUD.swift on demand into ~/.cache/bandgit/BandGitHUD."""
    cache_dir = Path.home() / ".cache" / "bandgit"
    cache_dir.mkdir(parents=True, exist_ok=True)
    binary = cache_dir / "BandGitHUD"

    # Locate bundled Swift source next to package or repo root
    candidates = [
        Path(__file__).resolve().parent / "macos_hud" / "BandGitHUD.swift",
        Path(__file__).resolve().parents[2] / "macos" / "BandGitHUD.swift",
    ]
    swift_src = next((c for c in candidates if c.is_file()), None)
    if swift_src is None:
        raise FileNotFoundError("BandGitHUD.swift source not found.")

    needs_build = (not binary.is_file()) or (swift_src.stat().st_mtime > binary.stat().st_mtime)
    if needs_build:
        swiftc = (
            "/Library/Developer/CommandLineTools/usr/bin/swiftc"
            if Path("/Library/Developer/CommandLineTools/usr/bin/swiftc").is_file()
            else shutil.which("swiftc")
        )
        if not swiftc:
            raise RuntimeError("Apple `swiftc` not found. Install Xcode Command Line Tools (`xcode-select --install`).")
        console.print("[dim]Building native macOS GarageBand Floating HUD (first run only)…[/dim]")
        sdk = "/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk"
        cmd = [swiftc, "-O"]
        if Path(sdk).is_dir():
            cmd += ["-sdk", sdk]
        cmd += [
            "-framework",
            "Cocoa",
            "-framework",
            "WebKit",
            str(swift_src),
            "-o",
            str(binary),
        ]
        subprocess.run(cmd, check=True)
    return binary


if __name__ == "__main__":
    main()
