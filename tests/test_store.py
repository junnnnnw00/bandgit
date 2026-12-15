"""Tests for content-addressed chunk store and deduplication."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from bandgit.store import ChunkStore, decode_chunk, encode_chunk


def test_encode_decode_roundtrip_compressible_and_incompressible() -> None:
    compressible = b"GarageBand ProjectData " * 1000
    enc = encode_chunk(compressible)
    assert enc[0] == 1  # zlib
    assert len(enc) < len(compressible) * 0.2
    assert decode_chunk(enc) == compressible

    random_bytes = os.urandom(64 * 1024)
    enc2 = encode_chunk(random_bytes)
    assert enc2[0] == 0  # raw
    assert decode_chunk(enc2) == random_bytes


def test_chunk_store_deduplication_and_mtime_restore(tmp_path: Path) -> None:
    repo = tmp_path / "demo.bandgit"
    store = ChunkStore(repo, chunk_size=1024 * 1024)
    store.ensure_dirs()

    src = tmp_path / "stem.wav"
    payload = b"RIFF" + os.urandom(2 * 1024 * 1024 + 123)
    src.write_bytes(payload)
    target_mtime = 1700000000_000_000_000
    os.utime(src, ns=(target_mtime, target_mtime))

    e1, s1 = store.ingest_file(src, "Media/Audio Files/stem.wav", category="audio")
    assert len(e1.chunks) == 3
    assert s1["new_chunks"] == 3

    # Ingest same content under another path -> 100% deduplicated
    src2 = tmp_path / "stem_copy.wav"
    src2.write_bytes(payload)
    e2, s2 = store.ingest_file(src2, "Media/Audio Files/stem_copy.wav", category="audio", use_cache=False)
    assert s2["new_chunks"] == 0
    assert s2["reused_chunks"] == 3
    assert e1.sha256 == e2.sha256

    # Materialize and verify byte-exact content + preserved mtime
    restored = tmp_path / "restored.wav"
    store.materialize_file(e1, restored)
    assert restored.read_bytes() == payload
    assert abs(restored.stat().st_mtime_ns - target_mtime) < 10_000_000


def test_chunk_integrity_error_detected(tmp_path: Path) -> None:
    store = ChunkStore(tmp_path / "r.bandgit")
    store.ensure_dirs()
    cid, _, _ = store.put_chunk_bytes(b"hello garageband")
    # Corrupt stored chunk
    p = store.chunk_path(cid)
    raw = bytearray(p.read_bytes())
    raw[-1] ^= 0xFF
    p.write_bytes(bytes(raw))
    with pytest.raises(ValueError, match="Corrupt local chunk"):
        store.get_chunk_bytes(cid)
