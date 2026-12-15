"""Structured diff engine for GarageBand snapshots.

Produces three complementary diff layers:
  1. File diff (added / removed / modified files inside `.band`, grouped by category)
  2. Project metadata diff (BPM, Key, Time Signature, Sample Rate, GarageBand version, audio stems)
  3. Track & mixer settings diff from `ProjectData` (volume + dB, pan, mute/header flag,
     plugins/presets, EQ parameter changes, regions moved/added/removed, automation edits)
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any

from ..store import FileEntry
from .bundle import BundleMetadata
from .projectdata import ProjectDataState, TrackState, AudioRegion


@dataclass
class FileChange:
    path: str
    status: str  # "added" | "removed" | "modified"
    category: str
    old_size: int | None = None
    new_size: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MetadataChange:
    field: str
    old_value: Any
    new_value: Any

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TrackChange:
    track_name: str
    channel_id: str
    status: str  # "added" | "removed" | "modified"
    changes: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RegionChange:
    region_name: str
    status: str  # "added" | "removed" | "modified"
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DiffResult:
    from_label: str
    to_label: str
    file_changes: list[FileChange] = field(default_factory=list)
    metadata_changes: list[MetadataChange] = field(default_factory=list)
    track_changes: list[TrackChange] = field(default_factory=list)
    region_changes: list[RegionChange] = field(default_factory=list)
    global_changes: list[str] = field(default_factory=list)
    audio_diff: dict[str, Any] | None = None

    @property
    def has_changes(self) -> bool:
        return bool(
            self.file_changes
            or self.metadata_changes
            or self.track_changes
            or self.region_changes
            or self.global_changes
        )

    def summary_lines(self) -> list[str]:
        """Short one-line human-readable bullet points suitable for commit logs."""
        lines: list[str] = []
        for mc in self.metadata_changes:
            lines.append(f"{mc.field}: {mc.old_value} → {mc.new_value}")
        for gc in self.global_changes:
            lines.append(gc)
        for tc in self.track_changes:
            if tc.status == "added":
                lines.append(f"+ Track '{tc.track_name}' added")
            elif tc.status == "removed":
                lines.append(f"- Track '{tc.track_name}' removed")
            else:
                lines.append(f"{tc.track_name}: {', '.join(tc.changes)}")
        for rc in self.region_changes:
            if rc.status == "added":
                lines.append(f"+ Region '{rc.region_name}' added")
            elif rc.status == "removed":
                lines.append(f"- Region '{rc.region_name}' removed")
            else:
                lines.append(f"Region '{rc.region_name}': {rc.detail}")
        audio_changes = [fc for fc in self.file_changes if fc.category == "audio"]
        if audio_changes:
            names = ", ".join(f"{c.status}:{c.path.rsplit('/', 1)[-1]}" for c in audio_changes[:4])
            lines.append(f"Audio files changed: {len(audio_changes)} ({names})")
        if not lines and self.file_changes:
            non_ui = [fc for fc in self.file_changes if fc.category != "ui"]
            if non_ui:
                lines.append(f"{len(non_ui)} project file(s) modified")
            else:
                lines.append(f"{len(self.file_changes)} UI/display state file(s) updated")
        return lines

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_label": self.from_label,
            "to_label": self.to_label,
            "has_changes": self.has_changes,
            "summary": self.summary_lines(),
            "file_changes": [c.to_dict() for c in self.file_changes],
            "metadata_changes": [c.to_dict() for c in self.metadata_changes],
            "track_changes": [c.to_dict() for c in self.track_changes],
            "region_changes": [c.to_dict() for c in self.region_changes],
            "global_changes": list(self.global_changes),
            "audio_diff": self.audio_diff,
        }


def compute_diff(
    from_label: str,
    to_label: str,
    old_files: list[FileEntry],
    new_files: list[FileEntry],
    old_meta: BundleMetadata | None = None,
    new_meta: BundleMetadata | None = None,
    old_pd: ProjectDataState | None = None,
    new_pd: ProjectDataState | None = None,
) -> DiffResult:
    """Compute file, metadata, track, and region diffs between two states."""
    result = DiffResult(from_label=from_label, to_label=to_label)

    # 1. File-level diff
    old_map = {f.path: f for f in old_files}
    new_map = {f.path: f for f in new_files}
    for path in sorted(set(old_map) | set(new_map)):
        o = old_map.get(path)
        n = new_map.get(path)
        if o is None and n is not None:
            result.file_changes.append(
                FileChange(path=path, status="added", category=n.category, new_size=n.size)
            )
        elif o is not None and n is None:
            result.file_changes.append(
                FileChange(path=path, status="removed", category=o.category, old_size=o.size)
            )
        elif o is not None and n is not None and o.sha256 != n.sha256:
            result.file_changes.append(
                FileChange(
                    path=path,
                    status="modified",
                    category=n.category,
                    old_size=o.size,
                    new_size=n.size,
                )
            )

    # 2. Metadata diff
    if old_meta and new_meta:
        meta_fields = [
            ("BPM", old_meta.bpm, new_meta.bpm),
            ("Key", f"{old_meta.song_key} {old_meta.song_gender_key}".strip(),
                    f"{new_meta.song_key} {new_meta.song_gender_key}".strip()),
            ("Time Signature",
             f"{old_meta.time_sig_num}/{old_meta.time_sig_den}" if old_meta.time_sig_num else "",
             f"{new_meta.time_sig_num}/{new_meta.time_sig_den}" if new_meta.time_sig_num else ""),
            ("Sample Rate", old_meta.sample_rate, new_meta.sample_rate),
            ("Track Count", old_meta.number_of_tracks, new_meta.number_of_tracks),
            ("GarageBand Version", old_meta.garageband_version, new_meta.garageband_version),
        ]
        for label, ov, nv in meta_fields:
            if ov != nv:
                result.metadata_changes.append(MetadataChange(label, ov, nv))

    # 3. ProjectData track & global state diff
    if old_pd and new_pd:
        _diff_projectdata(old_pd, new_pd, result)

    return result


def _diff_projectdata(
    old_pd: ProjectDataState,
    new_pd: ProjectDataState,
    result: DiffResult,
) -> None:
    # Header mute/state flag byte 282 (verified: pd_3 0x06 -> pd_4 0x04 toggled mute)
    ob = old_pd.header_flags_byte_282
    nb = new_pd.header_flags_byte_282
    if ob is not None and nb is not None and ob != nb:
        old_bit = bool(ob & 0x02)
        new_bit = bool(nb & 0x02)
        if old_bit != new_bit:
            state_txt = "Track mute toggled ON (unmuted → muted)" if not new_bit else "Track mute toggled OFF (muted → unmuted)"
            result.global_changes.append(
                f"{state_txt} [header@282: 0x{ob:02x} → 0x{nb:02x}]"
            )
        else:
            result.global_changes.append(
                f"Project header flags@282 changed: 0x{ob:02x} → 0x{nb:02x}"
            )

    # Tracks diff matched by channel_index
    old_tracks: dict[int, TrackState] = {t.channel_index: t for t in old_pd.tracks}
    new_tracks: dict[int, TrackState] = {t.channel_index: t for t in new_pd.tracks}

    for idx in sorted(set(old_tracks) | set(new_tracks)):
        ot = old_tracks.get(idx)
        nt = new_tracks.get(idx)
        if ot is None and nt is not None:
            result.track_changes.append(
                TrackChange(
                    track_name=nt.name,
                    channel_id=nt.channel_id,
                    status="added",
                    changes=[f"vol {nt.volume}, pan {nt.pan_display}"],
                )
            )
        elif ot is not None and nt is None:
            result.track_changes.append(
                TrackChange(
                    track_name=ot.name,
                    channel_id=ot.channel_id,
                    status="removed",
                )
            )
        elif ot is not None and nt is not None:
            changes: list[str] = []
            details: dict[str, Any] = {}

            if ot.name != nt.name:
                changes.append(f"renamed '{ot.name}' → '{nt.name}'")
                details["name"] = {"old": ot.name, "new": nt.name}

            if ot.volume != nt.volume or abs(ot.volume_precise - nt.volume_precise) >= 0.05:
                old_db = f"{ot.volume_db:+.1f} dB" if ot.volume_db is not None else "-∞ dB"
                new_db = f"{nt.volume_db:+.1f} dB" if nt.volume_db is not None else "-∞ dB"
                changes.append(
                    f"volume {ot.volume} → {nt.volume} ({old_db} → {new_db})"
                )
                details["volume"] = {
                    "old": ot.volume,
                    "new": nt.volume,
                    "old_precise": ot.volume_precise,
                    "new_precise": nt.volume_precise,
                    "old_db": ot.volume_db,
                    "new_db": nt.volume_db,
                }

            if ot.pan != nt.pan:
                changes.append(f"pan {ot.pan_display} → {nt.pan_display} ({ot.pan} → {nt.pan})")
                details["pan"] = {
                    "old": ot.pan,
                    "new": nt.pan,
                    "old_display": ot.pan_display,
                    "new_display": nt.pan_display,
                }

            if ot.flags_hex != nt.flags_hex:
                changes.append(f"channel flags 0x{ot.flags_hex} → 0x{nt.flags_hex}")
                details["flags"] = {"old": ot.flags_hex, "new": nt.flags_hex}

            # Compare plugins & presets & parameter digests
            plugin_changes = _diff_plugins(ot, nt)
            if plugin_changes:
                changes.extend(plugin_changes)
                details["plugins"] = plugin_changes

            if ot.automation_digest and nt.automation_digest and ot.automation_digest != nt.automation_digest:
                changes.append("automation modified")
                details["automation_changed"] = True

            if not changes and ot.strip_digest != nt.strip_digest:
                changes.append("channel strip settings/parameters modified")
                details["strip_modified"] = True

            if changes:
                result.track_changes.append(
                    TrackChange(
                        track_name=nt.name,
                        channel_id=nt.channel_id,
                        status="modified",
                        changes=changes,
                        details=details,
                    )
                )

    # Regions diff
    _diff_regions(old_pd.regions, new_pd.regions, result)


def _diff_plugins(ot: TrackState, nt: TrackState) -> list[str]:
    changes: list[str] = []
    old_by_name = {f"{p.slot_index}:{p.name}": p for p in ot.plugins}
    new_by_name = {f"{p.slot_index}:{p.name}": p for p in nt.plugins}

    for key in sorted(set(old_by_name) | set(new_by_name)):
        op = old_by_name.get(key)
        np = new_by_name.get(key)
        if op is None and np is not None:
            preset = f" ({np.preset})" if np.preset else ""
            changes.append(f"+plugin {np.name}{preset}")
        elif op is not None and np is None:
            changes.append(f"-plugin {op.name}")
        elif op is not None and np is not None:
            if op.preset != np.preset:
                changes.append(
                    f"plugin {np.name} preset '{op.preset or 'default'}' → '{np.preset or 'default'}'"
                )
            elif op.params_digest != np.params_digest:
                changes.append(f"plugin {np.name} parameters modified")
    return changes


def _diff_regions(
    old_regions: list[AudioRegion],
    new_regions: list[AudioRegion],
    result: DiffResult,
) -> None:
    old_map = {r.name: r for r in old_regions}
    new_map = {r.name: r for r in new_regions}
    for name in sorted(set(old_map) | set(new_map)):
        or_ = old_map.get(name)
        nr = new_map.get(name)
        if or_ is None and nr is not None:
            result.region_changes.append(RegionChange(name, "added"))
        elif or_ is not None and nr is None:
            result.region_changes.append(RegionChange(name, "removed"))
        elif or_ is not None and nr is not None:
            parts: list[str] = []
            if or_.position_ticks != nr.position_ticks:
                parts.append(f"position {or_.position_ticks} → {nr.position_ticks}")
            if or_.length_ticks != nr.length_ticks:
                parts.append(f"length {or_.length_ticks} → {nr.length_ticks}")
            if not parts and or_.digest != nr.digest:
                parts.append("region timing/trim edited")
            if parts:
                result.region_changes.append(
                    RegionChange(name, "modified", ", ".join(parts))
                )
