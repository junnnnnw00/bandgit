"""Scanner and plist reader for macOS GarageBand (`.band`) project packages.

Always excludes `Undo Data.nosync` and `.DS_Store`.
Reads `Alternatives/000/MetaData.plist` to determine which audio files are
actively required for playback (enabling lightweight lazy audio fetch).
"""

from __future__ import annotations

import os
import plistlib
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

from ..config import EXCLUDED_DIR_NAMES, EXCLUDED_FILE_NAMES


@dataclass
class BundleMetadata:
    """High-level metadata parsed from standard plists inside a `.band` package."""

    garageband_version: str = ""
    bundle_version: int | None = None
    bpm: float | None = None
    sample_rate: int | None = None
    song_key: str = ""
    song_gender_key: str = ""
    time_sig_num: int | None = None
    time_sig_den: int | None = None
    number_of_tracks: int | None = None
    audio_files: list[str] = field(default_factory=list)
    unused_audio_files: list[str] = field(default_factory=list)
    impulse_response_files: list[str] = field(default_factory=list)
    sampler_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "BundleMetadata":
        if not data:
            return cls()
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    @property
    def required_media_relpaths(self) -> set[str]:
        """Set of relative paths inside `.band` required for playback (e.g. `Media/Audio Files/Bass #42.wav`)."""
        req: set[str] = set()
        for rel in self.audio_files:
            norm = rel.lstrip("/")
            if norm.startswith("Media/"):
                req.add(norm)
            else:
                req.add(f"Media/{norm}")
        return req


def classify_band_file(rel_path: str) -> str:
    """Classify a relative path inside `.band` into a semantic category."""
    low = rel_path.lower()
    if low.endswith("/projectdata") or low == "projectdata":
        return "project"
    if low.startswith("media/"):
        return "audio"
    if low.endswith("metadata.plist") or low.endswith("projectinformation.plist"):
        return "metadata"
    if "displaystate" in low or low.endswith("windowimage.jpg"):
        return "ui"
    return "other"


def scan_band_files(band_path: Path) -> list[tuple[Path, str]]:
    """Return sorted `(abs_path, posix_rel_path)` pairs for all tracked files in `.band`.

    Excludes `Undo Data.nosync`, `.DS_Store`, and macOS metadata noise.
    """
    if not band_path.is_dir():
        raise FileNotFoundError(f"GarageBand package not found: {band_path}")

    files: list[tuple[Path, str]] = []
    for root, dirs, filenames in os.walk(band_path):
        # Prune excluded directories in-place so we never descend into Undo Data.nosync
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIR_NAMES)
        root_path = Path(root)
        for fname in sorted(filenames):
            if fname in EXCLUDED_FILE_NAMES or fname.startswith("._"):
                continue
            abs_p = root_path / fname
            if abs_p.is_symlink() or not abs_p.is_file():
                continue
            rel = abs_p.relative_to(band_path).as_posix()
            files.append((abs_p, rel))
    files.sort(key=lambda item: item[1])
    return files


def parse_bundle_metadata(band_path: Path) -> BundleMetadata:
    """Safely read `MetaData.plist` and `ProjectInformation.plist` from a `.band` package."""
    meta_bytes = None
    info_bytes = None
    mp = band_path / "Alternatives" / "000" / "MetaData.plist"
    ip = band_path / "Resources" / "ProjectInformation.plist"
    if mp.is_file():
        meta_bytes = mp.read_bytes()
    if ip.is_file():
        info_bytes = ip.read_bytes()
    return parse_bundle_metadata_bytes(meta_bytes, info_bytes)


def parse_bundle_metadata_bytes(
    meta_bytes: bytes | None, info_bytes: bytes | None
) -> BundleMetadata:
    """Parse MetaData.plist and ProjectInformation.plist from raw bytes."""
    bm = BundleMetadata()
    if info_bytes:
        try:
            info = plistlib.loads(info_bytes)
            bm.garageband_version = str(info.get("LastSavedFrom", ""))
            if "BundleVersion" in info:
                bm.bundle_version = int(info["BundleVersion"])
        except Exception:
            pass

    if meta_bytes:
        try:
            meta = plistlib.loads(meta_bytes)
            if "BeatsPerMinute" in meta:
                bm.bpm = float(meta["BeatsPerMinute"])
            if "SampleRate" in meta:
                bm.sample_rate = int(meta["SampleRate"])
            bm.song_key = str(meta.get("SongKey", ""))
            bm.song_gender_key = str(meta.get("SongGenderKey", ""))
            if "SongSignatureNumerator" in meta:
                bm.time_sig_num = int(meta["SongSignatureNumerator"])
            if "SongSignatureDenominator" in meta:
                bm.time_sig_den = int(meta["SongSignatureDenominator"])
            if "NumberOfTracks" in meta:
                bm.number_of_tracks = int(meta["NumberOfTracks"])
            bm.audio_files = [str(x) for x in meta.get("AudioFiles", [])]
            bm.unused_audio_files = [str(x) for x in meta.get("UnusedAudioFiles", [])]
            bm.impulse_response_files = [
                str(x) for x in meta.get("ImpulsResponsesFiles", [])
            ]
            bm.sampler_files = [
                str(x) for x in meta.get("SamplerInstrumentsFiles", [])
            ]
        except Exception:
            pass
    return bm
