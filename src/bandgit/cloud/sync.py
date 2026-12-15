"""Cloud synchronization: GitHub metadata repo + S3/R2 content-addressed chunks + lazy fetch."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Callable

from ..config import RemoteConfig, find_git_binary, repo_dir_for_band
from ..repo import BandRepo, Commit
from .s3 import ObjectStore, build_object_store


class CloudSync:
    """Coordinates GitHub (metadata/commits/refs/locks) + S3/R2 (audio & binary chunks)."""

    def __init__(self, repo: BandRepo, object_store: ObjectStore | None = None) -> None:
        self.repo = repo
        self._object_store = object_store
        self.git = find_git_binary()

    @property
    def object_store(self) -> ObjectStore:
        if self._object_store is None:
            self._object_store = build_object_store(self.repo.config.remote)
        return self._object_store

    # ---- Remote configuration ----

    def configure_remote(
        self,
        git_url: str | None = None,
        git_branch: str | None = None,
        s3_endpoint: str | None = None,
        s3_bucket: str | None = None,
        s3_region: str | None = None,
        s3_prefix: str | None = None,
        local_storage: Path | None = None,
    ) -> RemoteConfig:
        r = self.repo.config.remote
        if git_url is not None:
            r.git_url = git_url.strip()
        if git_branch is not None:
            r.git_branch = git_branch.strip() or "main"
        if local_storage is not None:
            r.storage_type = "local"
            r.local_storage_path = str(Path(local_storage).expanduser().resolve())
        elif s3_endpoint is not None or s3_bucket is not None:
            r.storage_type = "s3"
            if s3_endpoint is not None:
                r.s3_endpoint = s3_endpoint.strip()
            if s3_bucket is not None:
                r.s3_bucket = s3_bucket.strip()
            if s3_region is not None:
                r.s3_region = s3_region.strip() or "auto"
            if s3_prefix is not None:
                r.s3_prefix = s3_prefix.strip() or "chunks"

        self.repo.save_config()
        if r.git_url:
            self._ensure_meta_git(r.git_url, r.git_branch)
        return r

    # ---- Git metadata helpers ----

    def _run_git(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.git, *args],
            cwd=str(self.repo.meta_dir),
            capture_output=True,
            text=True,
            check=check,
        )

    def _ensure_meta_git(self, git_url: str, branch: str = "main") -> None:
        meta_git = self.repo.meta_dir / ".git"
        if not meta_git.exists():
            self._run_git(["init", "-b", branch])
            # Ensure local git author exists even on bare test machines
            if not self._run_git(["config", "--get", "user.name"], check=False).stdout.strip():
                self._run_git(["config", "user.name", "bandgit"])
                self._run_git(["config", "user.email", "bandgit@local"])
        remotes = self._run_git(["remote"], check=False).stdout.split()
        if "origin" in remotes:
            self._run_git(["remote", "set-url", "origin", git_url])
        else:
            self._run_git(["remote", "add", "origin", git_url])

    def commit_and_push_meta(self, commit_msg: str) -> bool:
        """Commit any changes inside `meta/` and push to configured GitHub/Git remote."""
        r = self.repo.config.remote
        if not r.git_url:
            return False
        self._ensure_meta_git(r.git_url, r.git_branch or "main")
        self._run_git(["add", "-A"])
        status = self._run_git(["status", "--porcelain"]).stdout.strip()
        if status:
            self._run_git(["commit", "-m", commit_msg])
        res = self._run_git(["push", "-u", "origin", r.git_branch or "main"], check=False)
        if res.returncode != 0:
            raise RuntimeError(
                f"Git metadata push rejected (remote may have newer commits or lock): "
                f"{res.stderr.strip()}"
            )
        return True

    def pull_meta(self) -> bool:
        """Pull latest metadata (`commits/`, `refs/`, `locks/`) from GitHub/Git remote."""
        r = self.repo.config.remote
        if not r.git_url:
            return False
        self._ensure_meta_git(r.git_url, r.git_branch or "main")
        branch = r.git_branch or "main"
        # Check if remote has any commits yet
        ls = self._run_git(["ls-remote", "--heads", "origin", branch], check=False)
        if ls.returncode != 0 or not ls.stdout.strip():
            return False
        self._run_git(["fetch", "origin", branch])
        # If local repo has commits, fast-forward/rebase cleanly; otherwise reset to origin/branch
        has_head = self._run_git(["rev-parse", "--verify", "HEAD"], check=False).returncode == 0
        if has_head:
            res = self._run_git(
                ["pull", "--rebase", "--autostash", "origin", branch], check=False
            )
            if res.returncode != 0:
                self._run_git(["rebase", "--abort"], check=False)
                raise RuntimeError(f"Metadata pull conflict: {res.stderr.strip()}")
        else:
            self._run_git(["checkout", "-B", branch, f"origin/{branch}"])
        self.repo.config = self.repo._load_config()
        return True

    # ---- Push / Pull / Lazy Fetch / Prune ----

    def push(
        self,
        ref: str | None = None,
        progress: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Upload missing chunks to S3/R2, then push metadata to GitHub."""
        commits = [self.repo.get_commit(ref)] if ref else self.repo.all_commits()
        all_chunks: set[str] = set()
        for c in commits:
            all_chunks.update(c.all_chunks())

        uploaded = 0
        skipped = 0
        uploaded_bytes = 0

        if self.repo.config.remote.storage_type:
            store = self.object_store
            local_available = [cid for cid in sorted(all_chunks) if self.repo.store.has_chunk(cid)]
            # Fetch remote chunk index in a single ListObjectsV2 call (orders of magnitude
            # faster than per-chunk HEAD requests over WAN / Cloudflare R2!)
            try:
                remote_existing = store.list_chunks()
            except Exception:
                remote_existing = None

            total = len(local_available)
            for idx, cid in enumerate(local_available, 1):
                already = (cid in remote_existing) if remote_existing is not None else store.exists(cid)
                if already:
                    skipped += 1
                else:
                    blob = self.repo.store.get_encoded_chunk(cid)
                    store.put(cid, blob)
                    uploaded += 1
                    uploaded_bytes += len(blob)
                if progress:
                    progress(idx, total, cid)

        meta_pushed = False
        if self.repo.config.remote.git_url:
            head_id = self.repo.head_commit_id() or "init"
            meta_pushed = self.commit_and_push_meta(
                f"bandgit push: {self.repo.config.project_name} @ {head_id[:8]}"
            )

        return {
            "uploaded_chunks": uploaded,
            "skipped_chunks": skipped,
            "uploaded_bytes": uploaded_bytes,
            "meta_pushed": meta_pushed,
        }

    def fetch_chunks(
        self,
        chunk_ids: set[str] | list[str],
        progress: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, int]:
        """Download only the specified missing chunks from S3/R2 into local cache."""
        missing = self.repo.store.missing_chunks(chunk_ids)
        if not missing:
            return {"downloaded_chunks": 0, "downloaded_bytes": 0}
        store = self.object_store
        dl_bytes = 0
        total = len(missing)
        for idx, cid in enumerate(missing, 1):
            blob = store.get(cid)
            self.repo.store.put_encoded_chunk(cid, blob, verify=True)
            dl_bytes += len(blob)
            if progress:
                progress(idx, total, cid)
        return {"downloaded_chunks": len(missing), "downloaded_bytes": dl_bytes}

    def fetch_commit_audio(
        self,
        ref: str = "HEAD",
        required_only: bool = True,
        include_bounce: bool = True,
        progress: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Lazy-fetch audio chunks needed by a commit (`required_only=True` uses MetaData.plist)."""
        commit = self.repo.get_commit(ref)
        needed: set[str] = set()
        for f in commit.files:
            if not required_only or f.required_for_playback or f.category != "audio":
                needed.update(f.chunks)
        if include_bounce and commit.bounce:
            needed.update(commit.bounce.chunks)
        res = self.fetch_chunks(needed, progress=progress)
        return {
            "commit_id": commit.id,
            "required_only": required_only,
            **res,
        }

    def pull(
        self,
        fetch_audio: bool = False,
        restore_working: bool = False,
        light: bool = True,
    ) -> dict[str, Any]:
        """Pull latest metadata from GitHub; optionally lazy-fetch & restore working `.band`."""
        old_head_id = self.repo.head_commit_id()
        # Only snapshot a safety backup if local working tree diverged from PRE-PULL HEAD
        if restore_working and old_head_id and self.repo.band_path.is_dir():
            pre_diff = self.repo._diff_commit_to_working(self.repo.get_commit(old_head_id))
            # Ignore missing non-required audio files in light working copies
            real_changes = [
                fc
                for fc in pre_diff.file_changes
                if not (light and fc.status == "removed" and fc.category == "audio")
            ]
            if real_changes or pre_diff.track_changes or pre_diff.metadata_changes:
                self.repo.snapshot(
                    message=f"Safety backup before pull (from {old_head_id[:8]})",
                    kind="safety",
                )

        pulled = self.pull_meta()
        fetched = {"downloaded_chunks": 0, "downloaded_bytes": 0}
        restored: dict[str, Any] | None = None

        head_id = self.repo.head_commit_id()
        if head_id and (fetch_audio or restore_working):
            # Always fetch lightweight non-audio files (ProjectData, plists)
            commit = self.repo.get_commit(head_id)
            needed: set[str] = set()
            for f in commit.files:
                if f.category != "audio":
                    needed.update(f.chunks)
                elif fetch_audio and (not light or f.required_for_playback):
                    needed.update(f.chunks)
            if commit.bounce:
                needed.update(commit.bounce.chunks)
            if needed and self.repo.config.remote.storage_type:
                fetched = self.fetch_chunks(needed)

            if restore_working:
                def _on_demand(cid: str) -> None:
                    self.fetch_chunks([cid])

                restored = self.repo.restore(
                    head_id,
                    light=light,
                    no_audio=not fetch_audio,
                    safety_backup=False,
                    switch_branch=False,
                    fetch_missing=_on_demand if self.repo.config.remote.storage_type else None,
                )

        return {
            "meta_pulled": pulled,
            "head": head_id,
            **fetched,
            "restored": restored,
        }

    def prune_local_audio(self, keep_head: bool = False) -> dict[str, Any]:
        """Reclaim local disk space by removing local audio chunks verified to exist in cloud.

        Always keeps lightweight project metadata / `ProjectData` chunks locally so
        offline `log` and `diff` remain instantaneous!
        """
        store = self.object_store
        remote_chunks = store.list_chunks()

        # Identify which chunks belong to non-audio metadata/project files (keep those!)
        keep_chunks: set[str] = set()
        head_id = self.repo.head_commit_id()
        for c in self.repo.all_commits():
            for f in c.files:
                if f.category != "audio":
                    keep_chunks.update(f.chunks)
                elif keep_head and c.id == head_id and f.required_for_playback:
                    keep_chunks.update(f.chunks)

        removed = 0
        freed_bytes = 0
        for cid in sorted(self.repo.store.list_local_chunks()):
            if cid in keep_chunks:
                continue
            if cid in remote_chunks:
                p = self.repo.store.chunk_path(cid)
                size = p.stat().st_size if p.is_file() else 0
                if self.repo.store.delete_chunk(cid):
                    removed += 1
                    freed_bytes += size

        return {"removed_chunks": removed, "freed_bytes": freed_bytes}

    @classmethod
    def clone_from_remote(
        cls,
        git_url: str,
        dest_dir: Path,
        light: bool = True,
        no_audio: bool = False,
        branch: str = "main",
        object_store_override: ObjectStore | None = None,
    ) -> tuple[BandRepo, dict[str, Any]]:
        """Clone a GarageBand project from GitHub metadata + lazy-fetch audio from S3/R2!"""
        dest_dir = Path(dest_dir).expanduser().resolve()
        dest_dir.mkdir(parents=True, exist_ok=True)
        git = find_git_binary()

        # Clone metadata into temp path first to read band_name
        tmp_meta = dest_dir / ".bandgit_clone_tmp_meta"
        if tmp_meta.exists():
            import shutil
            shutil.rmtree(tmp_meta)

        subprocess.run(
            [git, "clone", "--branch", branch, git_url, str(tmp_meta)],
            capture_output=True,
            text=True,
            check=True,
        )

        cfg = json.loads((tmp_meta / "project.json").read_text(encoding="utf-8"))
        band_name = cfg.get("band_name") or f"{cfg.get('project_name', 'project')}.band"
        band_path = dest_dir / band_name
        repo_dir = repo_dir_for_band(band_path)
        repo_dir.mkdir(parents=True, exist_ok=True)
        meta_dir = repo_dir / "meta"
        tmp_meta.rename(meta_dir)

        repo = BandRepo(repo_dir, band_path)
        repo.store.ensure_dirs()
        # Update git_url in case user cloned from a different mirror/path
        if not repo.config.remote.git_url:
            repo.config.remote.git_url = git_url
            repo.save_config()

        sync = cls(repo, object_store=object_store_override)
        head_id = repo.head_commit_id()
        restore_info: dict[str, Any] = {}
        if head_id:
            def _fetch(cid: str) -> None:
                sync.fetch_chunks([cid])

            restore_info = repo.restore(
                head_id,
                light=light,
                no_audio=no_audio,
                safety_backup=False,
                switch_branch=False,
                fetch_missing=_fetch if (object_store_override or repo.config.remote.storage_type) else None,
            )

        return repo, restore_info
