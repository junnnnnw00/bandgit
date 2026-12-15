"""Configuration, repository discovery, and path helpers for bandgit.

Security guarantee: Secrets (S3/R2 keys, GitHub tokens) are NEVER written to
any file inside a .bandgit repository or project.json. They are resolved at
runtime exclusively from environment variables or macOS Keychain.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

REPO_FORMAT_VERSION = 1
EXCLUDED_DIR_NAMES = frozenset({"Undo Data.nosync", ".DS_Store", "__MACOSX"})
EXCLUDED_FILE_NAMES = frozenset({".DS_Store", "._DS_Store"})

# Default fixed chunk size (4 MiB): fast SHA-256 in C (~1.5 GB/s on Apple Silicon)
# and ideal granularity for immutable GarageBand WAV audio stems.
DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024
SMALL_FILE_THRESHOLD = 4 * 1024 * 1024


def find_git_binary() -> str:
    """Return a working `git` executable path (preferring Homebrew / CLT on macOS)."""
    for candidate in (
        "/opt/homebrew/bin/git",
        "/usr/local/bin/git",
        "/Library/Developer/CommandLineTools/usr/bin/git",
        shutil.which("git"),
    ):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return "git"


def detect_default_author() -> str:
    """Resolve user identity from env, git config, or system username."""
    env_author = os.environ.get("BANDGIT_AUTHOR")
    if env_author:
        return env_author.strip()
    git = find_git_binary()
    try:
        name = subprocess.run(
            [git, "config", "--get", "user.name"],
            capture_output=True,
            text=True,
            timeout=2,
        ).stdout.strip()
        email = subprocess.run(
            [git, "config", "--get", "user.email"],
            capture_output=True,
            text=True,
            timeout=2,
        ).stdout.strip()
        if name and email:
            return f"{name} <{email}>"
        if name:
            return name
    except Exception:
        pass
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or "unknown"
    return f"{user}@{socket.gethostname()}"


def detect_owner_id() -> str:
    """Short collaborator identifier for locks."""
    env_user = os.environ.get("BANDGIT_USER")
    if env_user:
        return env_user.strip()
    git = find_git_binary()
    try:
        name = subprocess.run(
            [git, "config", "--get", "user.name"],
            capture_output=True,
            text=True,
            timeout=2,
        ).stdout.strip()
        if name:
            return name
    except Exception:
        pass
    return os.environ.get("USER") or "unknown"


@dataclass
class RemoteConfig:
    """Non-secret remote configuration stored in meta/project.json."""

    git_url: str = ""
    git_branch: str = "main"
    storage_type: str = ""  # "s3" (R2/S3/B2/MinIO) or "local"
    s3_endpoint: str = ""
    s3_bucket: str = ""
    s3_region: str = "auto"
    s3_prefix: str = "chunks"
    local_storage_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "RemoteConfig":
        if not data:
            return cls()
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


def global_config_path() -> Path:
    """User-level global defaults path (~/.config/bandgit/config.json). Never stores secrets."""
    env_override = os.environ.get("BANDGIT_GLOBAL_CONFIG")
    if env_override:
        return Path(env_override).expanduser().resolve()
    return Path.home() / ".config" / "bandgit" / "config.json"


def load_global_default_remote() -> RemoteConfig:
    """Load non-secret default remote settings (e.g., global Cloudflare R2 bucket)."""
    p = global_config_path()
    if not p.is_file():
        return RemoteConfig()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return RemoteConfig.from_dict(data.get("default_remote"))
    except Exception:
        return RemoteConfig()


def save_global_default_remote(remote: RemoteConfig) -> Path:
    """Persist non-secret default remote settings to ~/.config/bandgit/config.json."""
    p = global_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    if p.is_file():
        try:
            existing = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    # Never copy a per-project git_url into global defaults unless explicitly passed
    existing["default_remote"] = remote.to_dict()
    p.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return p


def clear_global_default_remote() -> None:
    p = global_config_path()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            data.pop("default_remote", None)
            p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception:
            pass


@dataclass
class ProjectConfig:
    """Repository metadata stored in meta/project.json (safe to commit to GitHub)."""

    format_version: int = REPO_FORMAT_VERSION
    project_name: str = ""
    band_name: str = ""
    created_at: str = ""
    chunk_size: int = DEFAULT_CHUNK_SIZE
    remote: RemoteConfig = field(default_factory=RemoteConfig)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["remote"] = self.remote.to_dict()
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProjectConfig":
        remote = RemoteConfig.from_dict(data.get("remote"))
        return cls(
            format_version=int(data.get("format_version", REPO_FORMAT_VERSION)),
            project_name=str(data.get("project_name", "")),
            band_name=str(data.get("band_name", "")),
            created_at=str(data.get("created_at", "")),
            chunk_size=int(data.get("chunk_size", DEFAULT_CHUNK_SIZE)),
            remote=remote,
        )


def repo_dir_for_band(band_path: Path) -> Path:
    """Return the sidecar .bandgit repository directory for a .band package.

    Example: /path/to/meaningful_stone.band -> /path/to/meaningful_stone.bandgit
    This keeps the .band bundle 100% untouched and avoids collisions when multiple
    .band projects live in ~/Music/GarageBand/.
    """
    band_path = band_path.expanduser().resolve()
    if band_path.suffix == ".band":
        return band_path.with_suffix(".bandgit")
    return band_path / ".bandgit"


def resolve_repo_and_band(target: str | Path | None = None) -> tuple[Path, Path]:
    """Resolve (repo_dir, band_path) from a user-supplied path or current directory.

    Accepts:
      - Path to a `.band` package (looks for sibling `<name>.bandgit`)
      - Path to a `.bandgit` directory (reads band_name from meta/project.json)
      - A workspace directory containing `.bandgit` or a single `*.bandgit`
    """
    p = Path(target).expanduser().resolve() if target else Path.cwd().resolve()

    if p.suffix == ".bandgit" and p.is_dir():
        repo_dir = p
        band_path = _band_path_from_repo(repo_dir)
        return repo_dir, band_path

    if p.suffix == ".band":
        repo_dir = repo_dir_for_band(p)
        if not repo_dir.is_dir():
            raise FileNotFoundError(
                f"No bandgit repository found for {p.name} (expected {repo_dir}). "
                f"Run `bandgit init {p}` first."
            )
        return repo_dir, p

    # Direct .bandgit inside directory
    if (p / ".bandgit").is_dir():
        repo_dir = p / ".bandgit"
        return repo_dir, _band_path_from_repo(repo_dir)

    # Walk upwards looking for .bandgit
    for parent in [p, *p.parents]:
        if (parent / ".bandgit").is_dir():
            repo_dir = parent / ".bandgit"
            return repo_dir, _band_path_from_repo(repo_dir)

    # Single *.bandgit in current directory
    candidates = sorted(p.glob("*.bandgit"))
    if len(candidates) == 1:
        repo_dir = candidates[0]
        return repo_dir, _band_path_from_repo(repo_dir)
    if len(candidates) > 1:
        names = ", ".join(c.name for c in candidates)
        raise FileNotFoundError(
            f"Multiple bandgit repositories found in {p}: {names}. "
            f"Specify the project path with `-p <project.band>`."
        )

    raise FileNotFoundError(
        f"No bandgit repository found at or above {p}. "
        f"Run `bandgit init <path/to/project.band>` first."
    )


def _band_path_from_repo(repo_dir: Path) -> Path:
    cfg_path = repo_dir / "meta" / "project.json"
    if cfg_path.is_file():
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        band_name = data.get("band_name")
        if band_name:
            # If sidecar foo.bandgit, band sits in repo_dir.parent
            candidate = repo_dir.parent / band_name
            return candidate
    if repo_dir.suffix == ".bandgit":
        return repo_dir.with_suffix(".band")
    raise FileNotFoundError(f"Cannot determine .band path for repository {repo_dir}")
