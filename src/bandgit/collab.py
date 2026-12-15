"""Lock-based collaboration (checkout / checkin, no merge) for binary `.band` projects.

Locks are stored in `meta/locks/lock.json` and synchronized via GitHub/Git
optimistic push concurrency:
  - Only one collaborator edits a project at a time (no corrupt binary merges).
  - `lock` / `checkout-lock` pulls latest metadata, checks existing lock, writes
    `lock.json`, and pushes atomically. If someone else grabbed the lock at the
    same moment, the git push fails cleanly and rolls back.
  - `status` and `locks` clearly show who holds the lock, since when, on what
    host/branch, and their note.
  - `checkin` snapshots, pushes audio chunks + metadata, and releases the lock.
"""

from __future__ import annotations

import json
import socket
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .cloud.sync import CloudSync
from .config import detect_owner_id
from .repo import BandRepo, Commit


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


@dataclass
class LockInfo:
    owner: str
    host: str
    branch: str
    acquired_at: str
    expires_at: str | None = None
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LockInfo":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def is_expired(self) -> bool:
        if not self.expires_at:
            return False
        try:
            exp = datetime.fromisoformat(self.expires_at.replace("Z", "+00:00"))
            return _utc_now() >= exp
        except Exception:
            return False


class LockError(RuntimeError):
    """Raised when a lock operation fails due to an active lock held by another user."""


class LockManager:
    """Manages project checkout locks in `meta/locks/lock.json`."""

    def __init__(self, repo: BandRepo, sync: CloudSync | None = None) -> None:
        self.repo = repo
        self.sync = sync or CloudSync(repo)
        self.lock_file = repo.locks_dir / "lock.json"

    def current_lock(self, pull_first: bool = False) -> LockInfo | None:
        if pull_first and self.repo.config.remote.git_url:
            self.sync.pull_meta()
        if not self.lock_file.is_file():
            return None
        try:
            info = LockInfo.from_dict(json.loads(self.lock_file.read_text(encoding="utf-8")))
            return info
        except Exception:
            return None

    def acquire(
        self,
        message: str = "",
        owner: str | None = None,
        ttl_hours: float | None = 24.0,
        force: bool = False,
    ) -> LockInfo:
        """Acquire exclusive editing lock (syncing with GitHub remote if configured)."""
        who = owner or detect_owner_id()
        has_remote = bool(self.repo.config.remote.git_url)

        if has_remote:
            self.sync.pull_meta()

        existing = self.current_lock(pull_first=False)
        if existing and not existing.is_expired() and not force:
            if existing.owner != who:
                raise LockError(
                    f"Project is currently locked by '{existing.owner}' on {existing.host} "
                    f"(branch: {existing.branch}, since {existing.acquired_at}"
                    f"{f', note: {existing.message!r}' if existing.message else ''}). "
                    f"Wait for them to check in, or use `--force` to break the lock."
                )

        now = _utc_now()
        expires = _iso(now + timedelta(hours=ttl_hours)) if ttl_hours else None
        info = LockInfo(
            owner=who,
            host=socket.gethostname(),
            branch=self.repo.current_branch() or "detached",
            acquired_at=_iso(now),
            expires_at=expires,
            message=message.strip(),
        )
        self.repo.locks_dir.mkdir(parents=True, exist_ok=True)
        prev_content = self.lock_file.read_text(encoding="utf-8") if self.lock_file.is_file() else None
        self.lock_file.write_text(
            json.dumps(info.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        if has_remote:
            try:
                self.sync.commit_and_push_meta(
                    f"bandgit lock: {who} ({info.branch})"
                    + (f" - {info.message}" if info.message else "")
                )
            except Exception as exc:
                # Roll back local lock commit if push lost a race!
                self._rollback_local_lock(prev_content)
                raise LockError(
                    f"Failed to acquire remote lock (another collaborator may have locked first): {exc}"
                ) from exc

        return info

    def release(self, owner: str | None = None, force: bool = False) -> LockInfo | None:
        """Release the active lock (only owner unless `--force`)."""
        who = owner or detect_owner_id()
        has_remote = bool(self.repo.config.remote.git_url)
        if has_remote:
            self.sync.pull_meta()

        existing = self.current_lock(pull_first=False)
        if not existing:
            return None

        if existing.owner != who and not existing.is_expired() and not force:
            raise LockError(
                f"Cannot unlock: lock is held by '{existing.owner}' (you are '{who}'). "
                "Pass `--force` to break their lock."
            )

        self.lock_file.unlink(missing_ok=True)
        if has_remote:
            self.sync.commit_and_push_meta(f"bandgit unlock: {who}")
        return existing

    def checkin(
        self,
        message: str = "",
        owner: str | None = None,
        bounce_path: Path | None = None,
        keep_lock: bool = False,
    ) -> dict[str, Any]:
        """Snapshot changes, push chunks + metadata to cloud, and release lock."""
        who = owner or detect_owner_id()
        existing = self.current_lock(pull_first=False)
        if existing and not existing.is_expired() and existing.owner != who:
            raise LockError(
                f"Cannot check in: project is locked by '{existing.owner}'."
            )

        commit: Commit | None = self.repo.snapshot(
            message=message,
            kind="milestone",
            bounce_path=bounce_path,
        )

        # Release lock before pushing metadata so snapshot + unlock land together!
        released: LockInfo | None = None
        if not keep_lock and self.lock_file.is_file():
            released = existing
            self.lock_file.unlink(missing_ok=True)

        push_res: dict[str, Any] = {}
        if self.repo.config.remote.storage_type or self.repo.config.remote.git_url:
            push_res = self.sync.push()

        return {
            "commit": commit,
            "released_lock": released,
            "push": push_res,
        }

    def checkout_lock(
        self,
        message: str = "",
        owner: str | None = None,
        light: bool = True,
    ) -> dict[str, Any]:
        """Pull latest version (with lazy audio fetch) and acquire exclusive edit lock."""
        pull_res: dict[str, Any] = {}
        if self.repo.config.remote.git_url:
            pull_res = self.sync.pull(fetch_audio=True, restore_working=True, light=light)
        lock = self.acquire(message=message, owner=owner)
        return {"lock": lock, "pull": pull_res}

    def _rollback_local_lock(self, prev_content: str | None) -> None:
        try:
            self.sync._run_git(["reset", "--hard", "HEAD~1"], check=False)
        except Exception:
            pass
        if prev_content is None:
            self.lock_file.unlink(missing_ok=True)
        else:
            self.lock_file.write_text(prev_content, encoding="utf-8")
