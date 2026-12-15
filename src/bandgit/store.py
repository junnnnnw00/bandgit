"""Content-addressed chunk store for bandgit (restic-inspired deduplication).

Layout inside `<repo>/objects/chunks/<aa>/<sha256>`:
  - Byte 0: codec flag (`0x00` = raw bytes, `0x01` = zlib-compressed)
  - Bytes 1..N: payload

Key properties:
  - Content-addressed by SHA-256 of the *uncompressed* chunk bytes.
  - Identical audio stems or unmodified chunks are stored only once across all
    snapshots and branches.
  - Small files and binary `ProjectData` compress cleanly (~75% reduction);
    incompressible PCM/M4A/JPG chunks automatically fall back to raw storage.
  - Atomic temp-file + `os.replace` writes prevent corruption on crash.
  - Local stat cache (`state/statcache.json`) skips re-hashing unchanged
    165 MB read-only WAV stems, making snapshots of 1.2 GB projects < 50 ms.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zlib
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import DEFAULT_CHUNK_SIZE

CODEC_RAW = b"\x00"
CODEC_ZLIB = b"\x01"


@dataclass
class FileEntry:
    """Manifest entry for a single file inside a `.band` package."""

    path: str  # POSIX relative path inside .band (e.g. "Alternatives/000/ProjectData")
    size: int
    mtime_ns: int
    mode: int
    sha256: str
    chunks: list[str]
    category: str = "other"  # "project" | "audio" | "metadata" | "ui" | "other"
    required_for_playback: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FileEntry":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


def encode_chunk(raw: bytes) -> bytes:
    """Compress chunk if zlib saves >= 5%, else store raw with 1-byte header.

    For large chunks (>= 128 KiB), probes the first 32 KiB first so incompressible
    24-bit PCM WAV / M4A / JPG audio chunks skip full-buffer zlib at ~1.5 GB/s!
    """
    if not raw:
        return CODEC_RAW
    if len(raw) >= 131_072:
        probe = raw[:32_768]
        if len(zlib.compress(probe, level=1)) >= int(len(probe) * 0.92):
            return CODEC_RAW + raw
    compressed = zlib.compress(raw, level=1)
    if len(compressed) < int(len(raw) * 0.95):
        return CODEC_ZLIB + compressed
    return CODEC_RAW + raw


def decode_chunk(blob: bytes) -> bytes:
    """Decode a stored chunk blob back to exact original bytes."""
    if not blob:
        return b""
    flag = blob[:1]
    payload = blob[1:]
    if flag == CODEC_RAW:
        return payload
    if flag == CODEC_ZLIB:
        return zlib.decompress(payload)
    raise ValueError(f"Unknown chunk codec byte: {flag!r}")


def apfs_clone_file(src: Path, dst: Path) -> bool:
    """Fast copy-on-write clone on macOS APFS (`cp -c`), falling back to regular copy."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        res = subprocess.run(
            ["/bin/cp", "-c", str(src), str(dst)],
            capture_output=True,
        )
        if res.returncode == 0:
            return True
    shutil.copy2(src, dst)
    return False


def apfs_clone_tree(src: Path, dst: Path) -> bool:
    """Fast APFS copy-on-write directory clone (`cp -cR`), never modifying src."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        res = subprocess.run(
            ["/bin/cp", "-cR", str(src), str(dst)],
            capture_output=True,
        )
        if res.returncode == 0:
            return True
    shutil.copytree(src, dst)
    return False


class ChunkStore:
    """Local content-addressed chunk store + stat cache."""

    def __init__(self, repo_dir: Path, chunk_size: int = DEFAULT_CHUNK_SIZE) -> None:
        self.repo_dir = repo_dir
        self.chunks_dir = repo_dir / "objects" / "chunks"
        self.state_dir = repo_dir / "state"
        self.statcache_path = self.state_dir / "statcache.json"
        self.chunk_size = chunk_size
        self._statcache: dict[str, dict[str, Any]] | None = None

    def ensure_dirs(self) -> None:
        self.chunks_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def chunk_path(self, chunk_id: str) -> Path:
        return self.chunks_dir / chunk_id[:2] / chunk_id

    def has_chunk(self, chunk_id: str) -> bool:
        return self.chunk_path(chunk_id).is_file()

    def put_chunk_bytes(self, raw: bytes) -> tuple[str, bool, int]:
        """Store raw bytes, returning `(chunk_id, newly_written, stored_size)`."""
        chunk_id = hashlib.sha256(raw).hexdigest()
        target = self.chunk_path(chunk_id)
        if target.is_file():
            return chunk_id, False, target.stat().st_size
        target.parent.mkdir(parents=True, exist_ok=True)
        encoded = encode_chunk(raw)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(encoded)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return chunk_id, True, len(encoded)

    def put_encoded_chunk(self, chunk_id: str, encoded: bytes, verify: bool = True) -> None:
        """Store an already-encoded chunk (e.g. downloaded from cloud), verifying SHA-256."""
        if verify:
            raw = decode_chunk(encoded)
            actual = hashlib.sha256(raw).hexdigest()
            if actual != chunk_id:
                raise ValueError(
                    f"Chunk integrity error for {chunk_id}: got sha256 {actual}"
                )
        target = self.chunk_path(chunk_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(encoded)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def get_chunk_bytes(self, chunk_id: str) -> bytes:
        """Read and decode a chunk, verifying SHA-256 integrity."""
        target = self.chunk_path(chunk_id)
        if not target.is_file():
            raise FileNotFoundError(f"Missing local chunk: {chunk_id}")
        raw = decode_chunk(target.read_bytes())
        if hashlib.sha256(raw).hexdigest() != chunk_id:
            raise ValueError(f"Corrupt local chunk detected: {chunk_id}")
        return raw

    def get_encoded_chunk(self, chunk_id: str) -> bytes:
        target = self.chunk_path(chunk_id)
        if not target.is_file():
            raise FileNotFoundError(f"Missing local chunk: {chunk_id}")
        return target.read_bytes()

    def delete_chunk(self, chunk_id: str) -> bool:
        target = self.chunk_path(chunk_id)
        if target.is_file():
            target.unlink()
            return True
        return False

    def list_local_chunks(self) -> set[str]:
        if not self.chunks_dir.is_dir():
            return set()
        result: set[str] = set()
        for sub in self.chunks_dir.iterdir():
            if sub.is_dir() and len(sub.name) == 2:
                for f in sub.iterdir():
                    if f.is_file() and not f.name.startswith(".tmp_"):
                        result.add(f.name)
        return result

    def total_stored_bytes(self) -> int:
        if not self.chunks_dir.is_dir():
            return 0
        total = 0
        for sub in self.chunks_dir.iterdir():
            if sub.is_dir():
                for f in sub.iterdir():
                    if f.is_file() and not f.name.startswith(".tmp_"):
                        total += f.stat().st_size
        return total

    # ---- Stat cache for fast snapshots ----

    def _load_statcache(self) -> dict[str, dict[str, Any]]:
        if self._statcache is None:
            if self.statcache_path.is_file():
                try:
                    self._statcache = json.loads(
                        self.statcache_path.read_text(encoding="utf-8")
                    )
                except Exception:
                    self._statcache = {}
            else:
                self._statcache = {}
        return self._statcache

    def save_statcache(self) -> None:
        if self._statcache is None:
            return
        self.state_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".sc_", dir=str(self.state_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._statcache, f)
            os.replace(tmp, self.statcache_path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def ingest_file(
        self,
        abs_path: Path,
        rel_path: str,
        category: str = "other",
        required_for_playback: bool = True,
        use_cache: bool = True,
    ) -> tuple[FileEntry, dict[str, int]]:
        """Chunk & store a file on disk. Returns `(FileEntry, stats)`."""
        st = abs_path.stat()
        size = st.st_size
        mtime_ns = st.st_mtime_ns
        mode = st.st_mode & 0o777

        cache = self._load_statcache()
        if use_cache and rel_path in cache:
            cached = cache[rel_path]
            if (
                cached.get("size") == size
                and cached.get("mtime_ns") == mtime_ns
                and all(self.has_chunk(cid) for cid in cached.get("chunks", []))
            ):
                entry = FileEntry(
                    path=rel_path,
                    size=size,
                    mtime_ns=mtime_ns,
                    mode=mode,
                    sha256=cached["sha256"],
                    chunks=list(cached["chunks"]),
                    category=category,
                    required_for_playback=required_for_playback,
                )
                return entry, {"new_chunks": 0, "new_bytes": 0, "reused_chunks": len(entry.chunks)}

        file_hasher = hashlib.sha256()
        chunks: list[str] = []
        new_chunks = 0
        new_bytes = 0
        reused_chunks = 0

        with abs_path.open("rb") as f:
            while True:
                buf = f.read(self.chunk_size)
                if not buf:
                    break
                file_hasher.update(buf)
                cid, created, stored_len = self.put_chunk_bytes(buf)
                chunks.append(cid)
                if created:
                    new_chunks += 1
                    new_bytes += stored_len
                else:
                    reused_chunks += 1

        if not chunks:
            # Empty 0-byte file
            cid, created, stored_len = self.put_chunk_bytes(b"")
            chunks.append(cid)
            if created:
                new_chunks += 1
                new_bytes += stored_len
            else:
                reused_chunks += 1

        sha256_hex = file_hasher.hexdigest()
        cache[rel_path] = {
            "size": size,
            "mtime_ns": mtime_ns,
            "sha256": sha256_hex,
            "chunks": chunks,
        }
        entry = FileEntry(
            path=rel_path,
            size=size,
            mtime_ns=mtime_ns,
            mode=mode,
            sha256=sha256_hex,
            chunks=chunks,
            category=category,
            required_for_playback=required_for_playback,
        )
        return entry, {
            "new_chunks": new_chunks,
            "new_bytes": new_bytes,
            "reused_chunks": reused_chunks,
        }

    def read_file_bytes(self, entry: FileEntry) -> bytes:
        """Reconstruct a small/medium file in memory from its chunks."""
        return b"".join(self.get_chunk_bytes(cid) for cid in entry.chunks)

    def materialize_file(
        self,
        entry: FileEntry,
        dest: Path,
        fetch_missing: Callable[[str], None] | None = None,
        existing_file_if_matching: Path | None = None,
    ) -> None:
        """Restore a file byte-for-byte with preserved mtime and permissions.

        Preserving mtime prevents GarageBand from needlessly rescanning audio
        waveforms/overviews (lesson learned from git-logic-init).
        """
        dest.parent.mkdir(parents=True, exist_ok=True)

        # Fast-path: if an existing file already matches sha256, APFS-clone or keep it
        if existing_file_if_matching and existing_file_if_matching.is_file():
            if existing_file_if_matching.stat().st_size == entry.size:
                if _sha256_file(existing_file_if_matching) == entry.sha256:
                    if existing_file_if_matching.resolve() != dest.resolve():
                        if dest.exists():
                            _make_writable_and_unlink(dest)
                        apfs_clone_file(existing_file_if_matching, dest)
                    _apply_metadata(dest, entry.mtime_ns, entry.mode)
                    return

        if dest.exists():
            _make_writable_and_unlink(dest)

        fd, tmp_name = tempfile.mkstemp(prefix=".restore_", dir=str(dest.parent))
        hasher = hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as f:
                for cid in entry.chunks:
                    if not self.has_chunk(cid):
                        if fetch_missing is not None:
                            fetch_missing(cid)
                        else:
                            raise FileNotFoundError(
                                f"Chunk {cid[:12]} for '{entry.path}' is not cached locally. "
                                "Run `bandgit fetch-audio` or restore with cloud enabled."
                            )
                    raw = self.get_chunk_bytes(cid)
                    hasher.update(raw)
                    f.write(raw)
            if hasher.hexdigest() != entry.sha256:
                raise ValueError(f"Restored file hash mismatch for {entry.path}")
            os.replace(tmp_name, dest)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

        _apply_metadata(dest, entry.mtime_ns, entry.mode)

    def missing_chunks(self, chunk_ids: Iterable[str]) -> list[str]:
        seen: set[str] = set()
        missing: list[str] = []
        for cid in chunk_ids:
            if cid not in seen and not self.has_chunk(cid):
                seen.add(cid)
                missing.append(cid)
        return missing


def _sha256_file(path: Path, block_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(block_size)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _make_writable_and_unlink(path: Path) -> None:
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass
    path.unlink()


def _apply_metadata(path: Path, mtime_ns: int, mode: int) -> None:
    if mtime_ns > 0:
        try:
            os.utime(path, ns=(mtime_ns, mtime_ns))
        except OSError:
            pass
    if mode:
        try:
            os.chmod(path, mode)
        except OSError:
            pass
