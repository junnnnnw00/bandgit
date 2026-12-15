"""Core local VCS repository engine for bandgit.

Repository layout (`<project>.bandgit/` or `<workspace>/.bandgit/`):
  meta/                     # Git-trackable metadata tree (syncs cleanly to GitHub!)
    project.json            # ProjectConfig (NEVER contains secrets)
    HEAD                    # "ref: refs/heads/main" or detached commit id
    refs/
      heads/<branch>        # commit id
    locks/
      lock.json             # collaboration lock (no merge)
    commits/
      <commit_id>.json      # commit manifest + parsed ProjectData summary + bounce metrics
  objects/
    chunks/<aa>/<sha256>    # local content-addressed chunk cache (deduplicated)
  state/
    statcache.json          # fast mtime/size hash cache for 1.2GB+ .band packages
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .audio import AudioMetrics, analyze_audio_file, compare_audio_metrics
from .config import (
    DEFAULT_CHUNK_SIZE,
    ProjectConfig,
    RemoteConfig,
    detect_default_author,
    load_global_default_remote,
    repo_dir_for_band,
)
from .parser.bundle import (
    BundleMetadata,
    classify_band_file,
    parse_bundle_metadata,
    parse_bundle_metadata_bytes,
    scan_band_files,
)
from .parser.diff import DiffResult, compute_diff
from .parser.projectdata import ProjectDataState, parse_projectdata
from .store import ChunkStore, FileEntry, apfs_clone_tree


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass
class BounceAttachment:
    filename: str
    size: int
    sha256: str
    chunks: list[str]
    metrics: AudioMetrics | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "size": self.size,
            "sha256": self.sha256,
            "chunks": list(self.chunks),
            "metrics": self.metrics.to_dict() if self.metrics else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "BounceAttachment | None":
        if not data:
            return None
        return cls(
            filename=str(data.get("filename", "")),
            size=int(data.get("size", 0)),
            sha256=str(data.get("sha256", "")),
            chunks=list(data.get("chunks", [])),
            metrics=AudioMetrics.from_dict(data.get("metrics")),
        )


@dataclass
class Commit:
    id: str
    parent: str | None
    branch: str
    author: str
    timestamp: str
    message: str
    kind: str = "milestone"  # "milestone" | "auto" | "safety"
    files: list[FileEntry] = field(default_factory=list)
    bundle_meta: BundleMetadata = field(default_factory=BundleMetadata)
    project_state: ProjectDataState = field(default_factory=ProjectDataState)
    diff_summary: list[str] = field(default_factory=list)
    bounce: BounceAttachment | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "parent": self.parent,
            "branch": self.branch,
            "author": self.author,
            "timestamp": self.timestamp,
            "message": self.message,
            "kind": self.kind,
            "files": [f.to_dict() for f in self.files],
            "bundle_meta": self.bundle_meta.to_dict(),
            "project_state": self.project_state.to_dict(),
            "diff_summary": list(self.diff_summary),
            "bounce": self.bounce.to_dict() if self.bounce else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Commit":
        return cls(
            id=str(data["id"]),
            parent=data.get("parent"),
            branch=str(data.get("branch", "main")),
            author=str(data.get("author", "")),
            timestamp=str(data.get("timestamp", "")),
            message=str(data.get("message", "")),
            kind=str(data.get("kind", "milestone")),
            files=[FileEntry.from_dict(f) for f in data.get("files", [])],
            bundle_meta=BundleMetadata.from_dict(data.get("bundle_meta")),
            project_state=ProjectDataState.from_dict(data.get("project_state")),
            diff_summary=list(data.get("diff_summary", [])),
            bounce=BounceAttachment.from_dict(data.get("bounce")),
        )

    def required_audio_chunks(self) -> set[str]:
        chunks: set[str] = set()
        for f in self.files:
            if f.required_for_playback:
                chunks.update(f.chunks)
        return chunks

    def all_chunks(self) -> set[str]:
        chunks: set[str] = set()
        for f in self.files:
            chunks.update(f.chunks)
        if self.bounce:
            chunks.update(self.bounce.chunks)
        return chunks


class BandRepo:
    """Main local repository controller for a GarageBand `.band` project."""

    def __init__(self, repo_dir: Path, band_path: Path) -> None:
        self.repo_dir = repo_dir.expanduser().resolve()
        self.band_path = band_path.expanduser().resolve()
        self.meta_dir = self.repo_dir / "meta"
        self.commits_dir = self.meta_dir / "commits"
        self.refs_heads_dir = self.meta_dir / "refs" / "heads"
        self.locks_dir = self.meta_dir / "locks"
        self.head_path = self.meta_dir / "HEAD"
        self.config_path = self.meta_dir / "project.json"
        self.config = self._load_config() if self.config_path.is_file() else ProjectConfig()
        self.store = ChunkStore(self.repo_dir, chunk_size=self.config.chunk_size)

    @classmethod
    def init(
        cls,
        band_path: Path,
        repo_dir: Path | None = None,
        initial_snapshot: bool = True,
        message: str = "Initial snapshot",
        author: str | None = None,
        bounce_path: Path | None = None,
    ) -> tuple["BandRepo", Commit | None]:
        band_path = band_path.expanduser().resolve()
        if not band_path.is_dir():
            raise FileNotFoundError(f"GarageBand package not found: {band_path}")
        if repo_dir is None:
            repo_dir = repo_dir_for_band(band_path)
        repo_dir = repo_dir.expanduser().resolve()
        if (repo_dir / "meta" / "project.json").is_file():
            raise FileExistsError(f"Repository already initialized at {repo_dir}")

        (repo_dir / "meta" / "commits").mkdir(parents=True, exist_ok=True)
        (repo_dir / "meta" / "refs" / "heads").mkdir(parents=True, exist_ok=True)
        (repo_dir / "meta" / "locks").mkdir(parents=True, exist_ok=True)

        default_remote = load_global_default_remote()
        # Inherit global S3/R2/local chunk backend automatically; keep per-project git_url empty
        inherited_remote = RemoteConfig(
            git_url="",
            git_branch=default_remote.git_branch or "main",
            storage_type=default_remote.storage_type,
            s3_endpoint=default_remote.s3_endpoint,
            s3_bucket=default_remote.s3_bucket,
            s3_region=default_remote.s3_region or "auto",
            s3_prefix=default_remote.s3_prefix or "chunks",
            local_storage_path=default_remote.local_storage_path,
        )
        cfg = ProjectConfig(
            project_name=band_path.stem,
            band_name=band_path.name,
            created_at=_utc_now_iso(),
            chunk_size=DEFAULT_CHUNK_SIZE,
            remote=inherited_remote,
        )
        (repo_dir / "meta" / "project.json").write_text(
            json.dumps(cfg.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (repo_dir / "meta" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

        repo = cls(repo_dir, band_path)
        repo.store.ensure_dirs()

        first_commit: Commit | None = None
        if initial_snapshot:
            first_commit = repo.snapshot(
                message=message,
                author=author,
                kind="milestone",
                bounce_path=bounce_path,
                allow_empty=True,
            )
        return repo, first_commit

    def _load_config(self) -> ProjectConfig:
        return ProjectConfig.from_dict(
            json.loads(self.config_path.read_text(encoding="utf-8"))
        )

    def save_config(self) -> None:
        self.meta_dir.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(
            json.dumps(self.config.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    # ---- Refs & HEAD ----

    def current_branch(self) -> str | None:
        if not self.head_path.is_file():
            return "main"
        raw = self.head_path.read_text(encoding="utf-8").strip()
        if raw.startswith("ref: refs/heads/"):
            return raw[len("ref: refs/heads/") :]
        return None  # detached HEAD

    def head_commit_id(self) -> str | None:
        if not self.head_path.is_file():
            return None
        raw = self.head_path.read_text(encoding="utf-8").strip()
        if raw.startswith("ref: "):
            ref_file = self.meta_dir / raw[len("ref: ") :]
            if ref_file.is_file():
                cid = ref_file.read_text(encoding="utf-8").strip()
                return cid or None
            return None
        return raw or None

    def set_branch_ref(self, branch: str, commit_id: str) -> None:
        ref_file = self.refs_heads_dir / branch
        ref_file.parent.mkdir(parents=True, exist_ok=True)
        ref_file.write_text(commit_id + "\n", encoding="utf-8")

    def list_branches(self) -> dict[str, str]:
        branches: dict[str, str] = {}
        if self.refs_heads_dir.is_dir():
            for p in sorted(self.refs_heads_dir.rglob("*")):
                if p.is_file():
                    name = p.relative_to(self.refs_heads_dir).as_posix()
                    branches[name] = p.read_text(encoding="utf-8").strip()
        cur = self.current_branch()
        if cur and cur not in branches:
            branches[cur] = ""
        return branches

    def create_branch(self, name: str, start_ref: str | None = None, switch: bool = False) -> str:
        name = name.strip()
        if not name or ".." in name or name.startswith("/") or " " in name:
            raise ValueError(f"Invalid branch name: {name!r}")
        ref_file = self.refs_heads_dir / name
        if ref_file.is_file():
            raise FileExistsError(f"Branch '{name}' already exists.")
        target_id = self.resolve_ref(start_ref) if start_ref else self.head_commit_id()
        if not target_id:
            raise ValueError("Cannot create branch before the first snapshot.")
        self.set_branch_ref(name, target_id)
        if switch:
            self.head_path.write_text(f"ref: refs/heads/{name}\n", encoding="utf-8")
        return target_id

    def delete_branch(self, name: str) -> None:
        if self.current_branch() == name:
            raise ValueError(f"Cannot delete currently checked-out branch '{name}'.")
        ref_file = self.refs_heads_dir / name
        if not ref_file.is_file():
            raise FileNotFoundError(f"Branch '{name}' not found.")
        ref_file.unlink()

    def resolve_ref(self, ref: str) -> str:
        """Resolve a branch name, HEAD, HEAD~N, or full/short commit SHA prefix."""
        ref = ref.strip()
        if ref == "HEAD":
            cid = self.head_commit_id()
            if not cid:
                raise ValueError("HEAD has no commits yet.")
            return cid

        if ref.startswith("HEAD~"):
            n_str = ref[5:] or "1"
            steps = int(n_str)
            cid = self.head_commit_id()
            for _ in range(steps):
                if not cid:
                    raise ValueError(f"Cannot resolve {ref}: history too short.")
                c = self.get_commit(cid)
                cid = c.parent
            if not cid:
                raise ValueError(f"Cannot resolve {ref}: history too short.")
            return cid

        # Branch name match
        branch_file = self.refs_heads_dir / ref
        if branch_file.is_file():
            return branch_file.read_text(encoding="utf-8").strip()

        # Exact commit id
        if (self.commits_dir / f"{ref}.json").is_file():
            return ref

        # Unique commit prefix match
        matches = [
            p.stem
            for p in self.commits_dir.glob(f"{ref}*.json")
            if p.is_file()
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous ref '{ref}': matches {', '.join(m[:10] for m in matches[:5])}")

        raise KeyError(f"Unknown ref or commit: '{ref}'")

    # ---- Commits ----

    def get_commit(self, commit_id: str) -> Commit:
        cid = self.resolve_ref(commit_id)
        p = self.commits_dir / f"{cid}.json"
        return Commit.from_dict(json.loads(p.read_text(encoding="utf-8")))

    def all_commits(self) -> list[Commit]:
        commits: list[Commit] = []
        if self.commits_dir.is_dir():
            for p in self.commits_dir.glob("*.json"):
                try:
                    commits.append(Commit.from_dict(json.loads(p.read_text(encoding="utf-8"))))
                except Exception:
                    continue
        commits.sort(key=lambda c: c.timestamp, reverse=True)
        return commits

    def log(
        self,
        ref: str = "HEAD",
        limit: int = 50,
        milestones_only: bool = False,
    ) -> list[Commit]:
        """Walk commit history from `ref` backwards."""
        try:
            cid: str | None = self.resolve_ref(ref)
        except (ValueError, KeyError):
            return []
        result: list[Commit] = []
        seen: set[str] = set()
        while cid and cid not in seen and len(result) < limit:
            seen.add(cid)
            c = self.get_commit(cid)
            if not milestones_only or c.kind == "milestone":
                result.append(c)
            cid = c.parent
        return result

    # ---- Snapshot ----

    def snapshot(
        self,
        message: str = "",
        author: str | None = None,
        kind: str = "milestone",
        bounce_path: Path | None = None,
        allow_empty: bool = False,
        ignore_ui_only: bool = False,
    ) -> Commit | None:
        """Capture an immutable, deduplicated snapshot of the `.band` package.

        Returns the new `Commit`, or `None` if nothing changed and `allow_empty=False`.
        """
        if not self.band_path.is_dir():
            raise FileNotFoundError(f"Working .band package missing: {self.band_path}")

        self.store.ensure_dirs()
        bundle_meta = parse_bundle_metadata(self.band_path)
        required_media = bundle_meta.required_media_relpaths

        scanned = scan_band_files(self.band_path)
        entries: list[FileEntry] = []
        total_new_bytes = 0
        total_new_chunks = 0
        pd_bytes: bytes | None = None

        for abs_p, rel in scanned:
            cat = classify_band_file(rel)
            if cat == "audio":
                req = (not required_media) or (rel in required_media) or rel.endswith(".mamd")
            else:
                req = True
            entry, stats = self.store.ingest_file(
                abs_p, rel, category=cat, required_for_playback=req
            )
            entries.append(entry)
            total_new_bytes += stats["new_bytes"]
            total_new_chunks += stats["new_chunks"]
            if rel == "Alternatives/000/ProjectData":
                pd_bytes = abs_p.read_bytes()

        self.store.save_statcache()

        pd_state = parse_projectdata(pd_bytes) if pd_bytes is not None else ProjectDataState()

        parent_id = self.head_commit_id()
        parent_commit = self.get_commit(parent_id) if parent_id else None

        diff_summary: list[str] = []
        if parent_commit is not None:
            diff_res = compute_diff(
                from_label=parent_commit.id[:8],
                to_label="working",
                old_files=parent_commit.files,
                new_files=entries,
                old_meta=parent_commit.bundle_meta,
                new_meta=bundle_meta,
                old_pd=parent_commit.project_state,
                new_pd=pd_state,
            )
            if not allow_empty and not diff_res.has_changes and bounce_path is None:
                return None
            if (
                ignore_ui_only
                and not allow_empty
                and bounce_path is None
                and not diff_res.track_changes
                and not diff_res.metadata_changes
                and not diff_res.region_changes
                and not diff_res.global_changes
                and all(fc.category == "ui" for fc in diff_res.file_changes)
            ):
                return None
            diff_summary = diff_res.summary_lines()

        # Auto-generate helpful commit message when omitted (great for Cmd+S auto-snapshots!)
        if not message.strip():
            if diff_summary:
                prefix = "auto: " if kind == "auto" else ""
                message = prefix + "; ".join(diff_summary[:3])
            else:
                message = "Auto snapshot" if kind == "auto" else "Snapshot"

        bounce_att: BounceAttachment | None = None
        if bounce_path is not None:
            bounce_att = self._ingest_bounce(Path(bounce_path).expanduser().resolve())

        branch = self.current_branch() or "detached"
        ts = _utc_now_iso()
        who = author or detect_default_author()

        # Deterministic commit ID derived from tree + parent + timestamp + message
        id_payload = json.dumps(
            {
                "parent": parent_id,
                "branch": branch,
                "author": who,
                "timestamp": ts,
                "message": message,
                "files": [(e.path, e.sha256) for e in entries],
                "bounce": bounce_att.sha256 if bounce_att else None,
            },
            sort_keys=True,
        ).encode("utf-8")
        commit_id = hashlib.sha256(id_payload).hexdigest()[:16]

        commit = Commit(
            id=commit_id,
            parent=parent_id,
            branch=branch,
            author=who,
            timestamp=ts,
            message=message,
            kind=kind,
            files=entries,
            bundle_meta=bundle_meta,
            project_state=pd_state,
            diff_summary=diff_summary,
            bounce=bounce_att,
        )

        self.commits_dir.mkdir(parents=True, exist_ok=True)
        (self.commits_dir / f"{commit_id}.json").write_text(
            json.dumps(commit.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        cur_branch = self.current_branch()
        if cur_branch:
            self.set_branch_ref(cur_branch, commit_id)
        else:
            self.head_path.write_text(commit_id + "\n", encoding="utf-8")

        return commit

    def _ingest_bounce(self, bounce_path: Path) -> BounceAttachment:
        entry, _ = self.store.ingest_file(
            bounce_path,
            rel_path=f"__bounce__/{bounce_path.name}",
            category="bounce",
            required_for_playback=False,
            use_cache=False,
        )
        metrics = analyze_audio_file(bounce_path)
        return BounceAttachment(
            filename=bounce_path.name,
            size=entry.size,
            sha256=entry.sha256,
            chunks=entry.chunks,
            metrics=metrics,
        )

    def attach_bounce(self, ref: str, bounce_path: Path) -> Commit:
        """Attach an audio bounce + LUFS/EQ/stereo metrics to an existing commit."""
        commit = self.get_commit(ref)
        commit.bounce = self._ingest_bounce(Path(bounce_path).expanduser().resolve())
        (self.commits_dir / f"{commit.id}.json").write_text(
            json.dumps(commit.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return commit

    def materialize_bounce(
        self,
        commit: Commit,
        dest_dir: Path,
        fetch_missing: Callable[[str], None] | None = None,
    ) -> Path | None:
        if not commit.bounce:
            return None
        dest = dest_dir / f"{commit.id}_{commit.bounce.filename}"
        if dest.is_file() and dest.stat().st_size == commit.bounce.size:
            return dest
        entry = FileEntry(
            path=commit.bounce.filename,
            size=commit.bounce.size,
            mtime_ns=0,
            mode=0o644,
            sha256=commit.bounce.sha256,
            chunks=commit.bounce.chunks,
            category="bounce",
            required_for_playback=False,
        )
        self.store.materialize_file(entry, dest, fetch_missing=fetch_missing)
        return dest

    # ---- Status & Diff ----

    def working_diff(self) -> DiffResult:
        """Diff HEAD commit against the live working `.band` package (read-only!)."""
        head_id = self.head_commit_id()
        if not head_id:
            return DiffResult(from_label="(empty)", to_label="working")
        head_commit = self.get_commit(head_id)
        return self._diff_commit_to_working(head_commit)

    def _diff_commit_to_working(self, base_commit: Commit) -> DiffResult:
        if not self.band_path.is_dir():
            return compute_diff(
                from_label=base_commit.id[:8],
                to_label="working (missing)",
                old_files=base_commit.files,
                new_files=[],
            )
        bundle_meta = parse_bundle_metadata(self.band_path)
        scanned = scan_band_files(self.band_path)
        # Fast read-only scan using statcache (never writes chunks)
        cache = self.store._load_statcache()
        working_entries: list[FileEntry] = []
        pd_bytes: bytes | None = None

        for abs_p, rel in scanned:
            st = abs_p.stat()
            cat = classify_band_file(rel)
            cached = cache.get(rel)
            if cached and cached.get("size") == st.st_size and cached.get("mtime_ns") == st.st_mtime_ns:
                sha = cached["sha256"]
            else:
                h = hashlib.sha256()
                with abs_p.open("rb") as f:
                    for block in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(block)
                sha = h.hexdigest()
            working_entries.append(
                FileEntry(
                    path=rel,
                    size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    mode=st.st_mode & 0o777,
                    sha256=sha,
                    chunks=[],
                    category=cat,
                )
            )
            if rel == "Alternatives/000/ProjectData":
                pd_bytes = abs_p.read_bytes()

        pd_state = parse_projectdata(pd_bytes) if pd_bytes is not None else ProjectDataState()
        return compute_diff(
            from_label=base_commit.id[:8],
            to_label="working",
            old_files=base_commit.files,
            new_files=working_entries,
            old_meta=base_commit.bundle_meta,
            new_meta=bundle_meta,
            old_pd=base_commit.project_state,
            new_pd=pd_state,
        )

    def diff(self, ref_a: str | None = None, ref_b: str | None = None) -> DiffResult:
        """Diff two commits, or HEAD vs working tree, or ref_a vs working tree."""
        if ref_a is None and ref_b is None:
            return self.working_diff()
        if ref_a is not None and ref_b is None:
            c_a = self.get_commit(ref_a)
            return self._diff_commit_to_working(c_a)
        assert ref_a is not None and ref_b is not None
        c_a = self.get_commit(ref_a)
        c_b = self.get_commit(ref_b)
        res = compute_diff(
            from_label=f"{c_a.id[:8]} ({c_a.message[:30]})",
            to_label=f"{c_b.id[:8]} ({c_b.message[:30]})",
            old_files=c_a.files,
            new_files=c_b.files,
            old_meta=c_a.bundle_meta,
            new_meta=c_b.bundle_meta,
            old_pd=c_a.project_state,
            new_pd=c_b.project_state,
        )
        if c_a.bounce and c_b.bounce:
            res.audio_diff = compare_audio_metrics(c_a.bounce.metrics, c_b.bounce.metrics)
        return res

    # ---- Safe Restore & Checkout ----

    def restore(
        self,
        ref: str,
        target_band: Path | None = None,
        light: bool = False,
        no_audio: bool = False,
        safety_backup: bool = True,
        switch_branch: bool = True,
        fetch_missing: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Restore a commit byte-for-byte into the working `.band` (or a separate clone).

        Safety guarantees:
          - If restoring in-place and uncommitted changes exist, automatically
            creates a `"safety"` backup snapshot first so no work is ever lost.
          - Reuses identical local audio files via APFS copy-on-write (`cp -c`).
          - `light=True` only materializes audio files listed in `MetaData.plist`
            (lazy fetch — skips unused audio stems!).
          - `no_audio=True` materializes only metadata & `ProjectData` (tiny download).
          - Preserves `Undo Data.nosync` directory structure cleanly.
        """
        is_branch = (self.refs_heads_dir / ref).is_file()
        commit = self.get_commit(ref)
        in_place = target_band is None
        dest_band = self.band_path if in_place else target_band.expanduser().resolve()

        backup_commit_id: str | None = None
        if in_place and safety_backup and self.band_path.is_dir():
            wd = self.working_diff()
            if wd.has_changes:
                bkp = self.snapshot(
                    message=f"Safety backup before restoring {ref} ({commit.id[:8]})",
                    kind="safety",
                )
                if bkp:
                    backup_commit_id = bkp.id

        # Build staging directory on same filesystem so APFS clones & atomic swap work
        dest_band.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(prefix=f".{dest_band.name}.restore_", dir=str(dest_band.parent))
        )
        restored_files = 0
        skipped_audio = 0

        try:
            for entry in commit.files:
                if no_audio and entry.category == "audio":
                    skipped_audio += 1
                    continue
                if light and entry.category == "audio" and not entry.required_for_playback:
                    skipped_audio += 1
                    continue
                existing = (dest_band / entry.path) if dest_band.is_dir() else None
                self.store.materialize_file(
                    entry,
                    staging / entry.path,
                    fetch_missing=fetch_missing,
                    existing_file_if_matching=existing,
                )
                restored_files += 1

            # Ensure empty Undo Data.nosync dir exists (GarageBand expects it)
            (staging / "Alternatives" / "000" / "Undo Data.nosync").mkdir(
                parents=True, exist_ok=True
            )

            # Swap staging into dest_band atomically via backup swap
            if dest_band.exists():
                old_tmp = Path(
                    tempfile.mkdtemp(prefix=f".{dest_band.name}.old_", dir=str(dest_band.parent))
                )
                old_tmp.rmdir()
                os.replace(dest_band, old_tmp)
                try:
                    os.replace(staging, dest_band)
                except Exception:
                    os.replace(old_tmp, dest_band)
                    raise
                shutil.rmtree(old_tmp, ignore_errors=True)
            else:
                os.replace(staging, dest_band)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise

        # Update HEAD if restoring in-place
        if in_place:
            if is_branch and switch_branch:
                self.head_path.write_text(f"ref: refs/heads/{ref}\n", encoding="utf-8")
            else:
                # Stay on current branch or detach?
                # Restoring an older commit updates working tree and moves HEAD to detached
                # unless user asked to stay on branch; let's mirror git checkout behavior.
                if switch_branch:
                    self.head_path.write_text(commit.id + "\n", encoding="utf-8")

        return {
            "commit_id": commit.id,
            "target": str(dest_band),
            "restored_files": restored_files,
            "skipped_audio": skipped_audio,
            "backup_commit_id": backup_commit_id,
            "branch": ref if (is_branch and switch_branch) else self.current_branch(),
        }

    def is_garageband_open(self) -> bool:
        """Check whether GarageBand currently has this `.band` project open (macOS)."""
        try:
            res = subprocess.run(
                ["pgrep", "-x", "GarageBand"],
                capture_output=True,
                timeout=2,
            )
            return res.returncode == 0
        except Exception:
            return False

    def storage_stats(self) -> dict[str, Any]:
        commits = self.all_commits()
        logical_bytes = sum(sum(f.size for f in c.files) for c in commits)
        stored_bytes = self.store.total_stored_bytes()
        local_chunks = self.store.list_local_chunks()
        all_ref_chunks: set[str] = set()
        for c in commits:
            all_ref_chunks.update(c.all_chunks())
        return {
            "commits": len(commits),
            "branches": len(self.list_branches()),
            "local_chunks": len(local_chunks),
            "referenced_chunks": len(all_ref_chunks),
            "missing_local_chunks": len(all_ref_chunks - local_chunks),
            "logical_bytes": logical_bytes,
            "stored_bytes": stored_bytes,
            "dedup_ratio": round(logical_bytes / stored_bytes, 2) if stored_bytes > 0 else 1.0,
        }
