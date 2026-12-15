"""GarageBand `.band` package & `ProjectData` binary parsers + structured diff."""

from .bundle import BundleMetadata, scan_band_files, parse_bundle_metadata
from .projectdata import ProjectDataState, TrackState, PluginSlot, AudioRegion, parse_projectdata
from .diff import DiffResult, compute_diff

__all__ = [
    "BundleMetadata",
    "scan_band_files",
    "parse_bundle_metadata",
    "ProjectDataState",
    "TrackState",
    "PluginSlot",
    "AudioRegion",
    "parse_projectdata",
    "DiffResult",
    "compute_diff",
]
