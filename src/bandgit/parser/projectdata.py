"""Read-only, fault-tolerant binary parser for GarageBand / Logic `ProjectData`.

IMPORTANT SAFETY DESIGN:
  - The `ProjectData` format is Apple's undocumented proprietary binary format.
  - This parser is strictly READ-ONLY (used for inspection & diffing).
  - Snapshots and restores ALWAYS preserve `ProjectData` byte-for-byte intact.
  - Any unknown chunks or version variations degrade gracefully with warnings
    rather than crashing.

Format structure verified against GarageBand 10.4.15 (`meaningful_stone.band`,
`18i8 meaningful_stone.band`, and isolated fader/mute experiments `pd_0..pd_4`):
  - Root magic: `23 47 C0 AB` (little-endian container), `gnoS` ("Song") at +24.
  - Header state byte at offset 282 (`0x11a`): tracks mute/state flag bit `0x02`.
  - Channel strip records anchored by 16-byte space-prefixed ASCII `" Audio N\\x00..."`:
      * +16..+19 : signature `ab f7 d7 cf` (active) or `ab f7 d3 cf` (unused)
      * +20..+23 : channel flags (`u32 LE`, e.g. `0x04` active; bit `0x0800` / byte +21 flags)
      * +25      : integer fader volume (0..127; 90 = 0.0 dB nominal, 127 = +6.0 dB)
      * +29      : pan (0..127; 64 = Center, <64 = Left, >64 = Right)
      * +56..+59 : high-resolution volume (`u32 LE`: `byte[3]` = int vol, `bytes[0..2]` = fraction / 2^24)
      * Following the strip header: `UCuA` ("AuCU") AudioUnit/plugin slots with plugin names,
        `.pst` preset names, and embedded `bplist00` NSKeyedArchiver parameter dictionaries.
  - Environment track records anchored by `ivnE` ("Envi"):
      * +190..+191 : channel kind (`(128, 16)` = Audio Track, `(0, 0)` = Aux Bus,
                     `(0, 20)` = Master Out, `(0, 24)` = Master Track)
      * +194       : track name byte length
      * +196       : UTF-8/Latin-1 user-visible track name (e.g. `"Drum Right #48"`)
      * Audio tracks appear in exact channel order matching `" Audio 1"`, `" Audio 2"`, ...
  - Audio regions anchored by `gRuA` ("AuRg"):
      * Region name, file reference ID, timing/position header words, raw chunk digest.
  - Automation blocks anchored by `vEuA` ("AuEv"):
      * Per-track automation/event data digest.
"""

from __future__ import annotations

import hashlib
import math
import re
import struct
from dataclasses import dataclass, field, asdict
from typing import Any

PROJECTDATA_MAGIC = b"\x23\x47\xc0\xab"

_RE_TAG = re.compile(rb"[A-Za-z]{4}[\x01\x02\x03]\x00")
_RE_AUDIO_CHANNEL = re.compile(rb" Audio (\d+)\x00")
_RE_PRINTABLE = re.compile(rb"[ -~]{3,80}")

# Known Apple built-in plugin names inside UCuA chunks
KNOWN_PLUGINS = (
    "Channel EQ",
    "Compressor",
    "Noise Gate",
    "Limiter",
    "Adaptive Limiter",
    "Space Designer",
    "ChromaVerb",
    "SilverVerb",
    "Tape Delay",
    "Stereo Delay",
    "Echo",
    "Chorus",
    "Flanger",
    "Phaser",
    "Tremolo",
    "AutoFilter",
    "Distortion",
    "Overdrive",
    "Bitcrusher",
    "Amp Designer",
    "Bass Amp Designer",
    "Pedalboard",
    "Pitch Correction",
    "Vocal Transformer",
    "Multipressor",
    "DeEsser",
    "DeEsser 2",
    "Gain",
    "Direction Mixer",
    "Exciter",
    "SubBass",
    "EnVerb",
    "Single Band EQ",
    "Linear Phase EQ",
    "Vintage Console EQ",
    "Vintage Graphic EQ",
    "Vintage Tube EQ",
)


def volume_to_db(vol: float) -> float | None:
    """Convert GarageBand/Logic fader value (0..127, 90 ≈ 0.0 dB) to approximate dB."""
    if vol <= 0.0:
        return None  # -inf dB
    if vol >= 90.0:
        # 90 -> 0.0 dB, 127 -> +6.0 dB (linear in upper taper)
        return round(((vol - 90.0) / 37.0) * 6.0, 2)
    # 0..90 logarithmic taper (~ -60 dB .. 0 dB)
    ratio = vol / 90.0
    return round(20.0 * math.log10(ratio) * 1.5, 2)


def format_pan(pan: int) -> str:
    """Format MIDI-style pan byte (0..127, 64=Center) as L64..C..R63."""
    delta = pan - 64
    if delta == 0:
        return "C"
    if delta < 0:
        return f"L{abs(delta)}"
    return f"R{delta}"


@dataclass
class PluginSlot:
    """A plugin / insert slot inside a channel strip (`UCuA` block)."""

    slot_index: int
    name: str
    preset: str = ""
    params_digest: str = ""  # SHA-256[:12] of slot parameter payload for change detection
    bypassed: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PluginSlot":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class TrackState:
    """Parsed mixer & channel-strip state for a single track."""

    channel_index: int  # 1-based Audio channel index (Audio 1 -> 1)
    channel_id: str  # e.g. "Audio 4"
    name: str  # User-visible name from Envi, e.g. "Drum Right #48"
    kind: str = "audio"  # "audio" | "aux" | "master"
    active: bool = True
    volume: int = 90  # 0..127 integer fader
    volume_precise: float = 90.0  # high-res fader value
    volume_db: float | None = 0.0
    pan: int = 64  # 0..127 (64 = C)
    pan_display: str = "C"
    flags_hex: str = ""
    eq_params_digest: str = ""
    plugins: list[PluginSlot] = field(default_factory=list)
    automation_digest: str = ""
    strip_digest: str = ""  # SHA-256[:12] of full channel strip bytes (catches any unparsed tweak)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["plugins"] = [p.to_dict() for p in self.plugins]
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TrackState":
        plugins = [PluginSlot.from_dict(p) for p in data.get("plugins", [])]
        known = {
            k: v
            for k, v in data.items()
            if k in cls.__dataclass_fields__ and k != "plugins"
        }
        return cls(plugins=plugins, **known)


@dataclass
class AudioRegion:
    """Parsed audio region (`gRuA` / `AuRg`) summary."""

    index: int
    name: str
    file_ref: int = 0
    position_ticks: int = 0
    length_ticks: int = 0
    digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AudioRegion":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class ProjectDataState:
    """Structured snapshot of parsed GarageBand `ProjectData`."""

    valid_magic: bool = False
    size_bytes: int = 0
    sha256: str = ""
    header_flags_byte_282: int | None = None
    tracks: list[TrackState] = field(default_factory=list)
    aux_buses: list[str] = field(default_factory=list)
    regions: list[AudioRegion] = field(default_factory=list)
    tag_counts: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid_magic": self.valid_magic,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "header_flags_byte_282": self.header_flags_byte_282,
            "tracks": [t.to_dict() for t in self.tracks],
            "aux_buses": list(self.aux_buses),
            "regions": [r.to_dict() for r in self.regions],
            "tag_counts": dict(self.tag_counts),
            "warnings": list(self.warnings),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ProjectDataState":
        if not data:
            return cls()
        return cls(
            valid_magic=bool(data.get("valid_magic", False)),
            size_bytes=int(data.get("size_bytes", 0)),
            sha256=str(data.get("sha256", "")),
            header_flags_byte_282=data.get("header_flags_byte_282"),
            tracks=[TrackState.from_dict(t) for t in data.get("tracks", [])],
            aux_buses=list(data.get("aux_buses", [])),
            regions=[AudioRegion.from_dict(r) for r in data.get("regions", [])],
            tag_counts=dict(data.get("tag_counts", {})),
            warnings=list(data.get("warnings", [])),
        )


def parse_projectdata(data: bytes) -> ProjectDataState:
    """Parse `Alternatives/000/ProjectData` bytes safely without ever raising."""
    state = ProjectDataState(
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )
    if len(data) < 32:
        state.warnings.append("ProjectData is shorter than 32 bytes")
        return state

    state.valid_magic = data[:4] == PROJECTDATA_MAGIC
    if not state.valid_magic:
        state.warnings.append(
            f"Unexpected ProjectData magic: {data[:4].hex()} (expected 2347c0ab)"
        )

    if len(data) > 282:
        state.header_flags_byte_282 = data[282]

    # 1. Count reversed-FourCC structural tags
    try:
        counts: dict[str, int] = {}
        for m in _RE_TAG.finditer(data):
            tag = m.group()[:4][::-1].decode("ascii", errors="replace")
            counts[tag] = counts.get(tag, 0) + 1
        state.tag_counts = dict(sorted(counts.items(), key=lambda kv: -kv[1]))
    except Exception as exc:
        state.warnings.append(f"Tag scan warning: {exc}")

    # 2. Parse Envi (ivnE) track names & aux buses + nearby AuEv automation digests
    envi_audio_names: list[str] = []
    envi_automation: dict[int, str] = {}
    try:
        envi_audio_names, state.aux_buses, envi_automation = _parse_envi_tracks(data)
    except Exception as exc:
        state.warnings.append(f"Envi parse warning: {exc}")

    # 3. Parse Audio N channel strips (volume, pan, plugins, EQ, flags)
    try:
        state.tracks = _parse_audio_channels(data, envi_audio_names, envi_automation)
    except Exception as exc:
        state.warnings.append(f"Channel strip parse warning: {exc}")

    # 4. Parse Audio Regions (gRuA / AuRg)
    try:
        state.regions = _parse_audio_regions(data)
    except Exception as exc:
        state.warnings.append(f"Audio region parse warning: {exc}")

    return state


def _parse_envi_tracks(data: bytes) -> tuple[list[str], list[str], dict[int, str]]:
    """Extract ordered user track names, aux buses, and automation digests from `ivnE` chunks."""
    hits = [m.start() for m in re.finditer(rb"ivnE", data)]
    audio_names: list[str] = []
    aux_buses: list[str] = []
    automation_digests: dict[int, str] = {}

    for idx, off in enumerate(hits):
        if off + 200 > len(data):
            continue
        end = hits[idx + 1] if idx + 1 < len(hits) else min(len(data), off + 1024)
        kind_b0 = data[off + 190]
        kind_b1 = data[off + 191]
        name_len = data[off + 194]
        if name_len == 0 or off + 196 + name_len > len(data):
            continue
        raw_name = data[off + 196 : off + 196 + name_len]
        try:
            name = raw_name.decode("utf-8", errors="replace").strip("\x00").strip()
        except Exception:
            continue
        if not name:
            continue

        # (128, 16) = Audio Track channel object
        if kind_b0 == 128 and kind_b1 == 16:
            track_num = len(audio_names) + 1
            audio_names.append(name)
            # Check for trailing AuEv (vEuA) block belonging to this Envi object
            seg = data[off:end]
            auev_pos = seg.find(b"vEuA")
            if auev_pos != -1:
                automation_digests[track_num] = hashlib.sha256(
                    seg[auev_pos:]
                ).hexdigest()[:12]
        elif kind_b0 == 0 and kind_b1 == 0:
            # Filter out system environment objects (Input View, MIDI Click, etc.)
            if off > 500_000 or "/" in name or "Hall" in name or "Ambience" in name or "Plate" in name:
                if name not in (
                    "Not Assigned",
                    "MIDI Click",
                    "Folder",
                    "Sequencer Input",
                    "Physical Input",
                    "Input View",
                    "Input Notes",
                    "Preview",
                    "Click",
                    "Bus 1",
                    "Bus 2",
                ):
                    aux_buses.append(name)

    return audio_names, aux_buses, automation_digests


def _parse_audio_channels(
    data: bytes,
    envi_audio_names: list[str],
    envi_automation: dict[int, str],
) -> list[TrackState]:
    """Parse ` Audio N` channel strip records."""
    matches = list(_RE_AUDIO_CHANNEL.finditer(data))
    tracks: list[TrackState] = []

    for i, m in enumerate(matches):
        off = m.start()
        chan_num = int(m.group(1))
        if off + 64 > len(data):
            continue

        # Verify channel strip signature at +16..+19 (`ab f7 d7 cf` active, `ab f7 d3 cf` unused)
        sig = data[off + 16 : off + 20]
        if sig[:2] != b"\xab\xf7":
            continue

        is_active = sig == b"\xab\xf7\xd7\xcf"
        flags_bytes = data[off + 20 : off + 24]
        vol_int = data[off + 25]
        pan_int = data[off + 29]

        # High-resolution volume at +56..+59 (u32 LE: high byte = integer vol, low 24 bits = fraction)
        hires_raw = struct.unpack_from("<I", data, off + 56)[0]
        hires_int = (hires_raw >> 24) & 0xFF
        hires_frac = (hires_raw & 0xFFFFFF) / float(1 << 24)
        if hires_int == vol_int:
            vol_precise = round(hires_int + hires_frac, 3)
        else:
            vol_precise = float(vol_int)

        # Slice belonging to this channel strip (up to next Audio N or +40KB cap)
        next_off = matches[i + 1].start() if i + 1 < len(matches) else min(len(data), off + 40_000)
        span = min(next_off - off, 40_000)
        seg = data[off : off + span]

        # Skip inactive placeholder slots (`ab f7 d3 cf` vs active `ab f7 d7 cf`)
        if not is_active:
            continue

        plugins, eq_digest = _parse_channel_plugins(seg)
        display_name = (
            envi_audio_names[chan_num - 1]
            if 0 < chan_num <= len(envi_audio_names)
            else f"Audio {chan_num}"
        )

        # Digest of channel strip excluding header vol/pan bytes so we can notice deeper changes
        strip_digest = hashlib.sha256(seg[64:]).hexdigest()[:12]

        tracks.append(
            TrackState(
                channel_index=chan_num,
                channel_id=f"Audio {chan_num}",
                name=display_name,
                kind="audio",
                active=is_active,
                volume=vol_int,
                volume_precise=vol_precise,
                volume_db=volume_to_db(vol_precise),
                pan=pan_int,
                pan_display=format_pan(pan_int),
                flags_hex=flags_bytes.hex(),
                eq_params_digest=eq_digest,
                plugins=plugins,
                automation_digest=envi_automation.get(chan_num, ""),
                strip_digest=strip_digest,
            )
        )

    return tracks


def _parse_channel_plugins(seg: bytes) -> tuple[list[PluginSlot], str]:
    """Extract plugins, presets, and EQ parameter digests from `UCuA` blocks inside a channel strip."""
    hits = [m.start() for m in re.finditer(rb"UCuA", seg)]
    plugins: list[PluginSlot] = []
    eq_digest = ""
    slot_idx = 0

    for i, pos in enumerate(hits):
        end = hits[i + 1] if i + 1 < len(hits) else len(seg)
        block = seg[pos:end]
        if len(block) < 32:
            continue

        # Extract printable strings from the start of the plugin block
        strings = [
            s.decode("latin1", errors="ignore")
            for s in _RE_PRINTABLE.findall(block[:512])
        ]

        plugin_name = ""
        preset_name = ""

        for s in strings:
            if not plugin_name:
                for known in KNOWN_PLUGINS:
                    if known in s:
                        plugin_name = known
                        break
            if not preset_name:
                if ".pst" in s:
                    # Clean leading control/prefix chars (e.g. "#default.pst" -> "default.pst")
                    idx_pst = s.find(".pst")
                    candidate = s[: idx_pst + 4].lstrip("# ")
                    preset_name = candidate
                elif "#Custom#" in s:
                    preset_name = "Custom"

        # Also check for third-party Audio Unit embedded bplist00 blocks
        if not plugin_name and b"bplist00" in block:
            # Check for AU manufacturer/plugin descriptor strings inside bplist
            au_match = re.search(rb"([A-Z][A-Za-z0-9 _\-]{3,32})\x00", block[:512])
            if au_match:
                cand = au_match.group(1).decode("latin1", errors="ignore").strip()
                if cand and not cand.startswith(("NS", "CF", "UCuA")):
                    plugin_name = f"AU: {cand}"

        if plugin_name:
            params_digest = hashlib.sha256(block).hexdigest()[:12]
            plugins.append(
                PluginSlot(
                    slot_index=slot_idx,
                    name=plugin_name,
                    preset=preset_name,
                    params_digest=params_digest,
                )
            )
            if "EQ" in plugin_name and not eq_digest:
                eq_digest = params_digest
            slot_idx += 1

    return plugins, eq_digest


def _parse_audio_regions(data: bytes) -> list[AudioRegion]:
    """Extract Audio Region records (`gRuA` / `AuRg`)."""
    hits = [m.start() for m in re.finditer(rb"gRuA", data)]
    regions: list[AudioRegion] = []

    for idx, off in enumerate(hits):
        if off + 128 > len(data):
            continue
        end = hits[idx + 1] if idx + 1 < len(hits) else min(len(data), off + 512)
        block = data[off : min(end, off + 360)]

        # Header u32s at +4..+36
        hdr = struct.unpack_from("<8I", data, off + 4)
        file_ref = hdr[1]
        pos_ticks = hdr[2]
        len_ticks = hdr[6]

        # Region name sits near +112 inside the gRuA block
        name = ""
        name_slice = block[80:220]
        m = re.search(rb"([A-Za-z0-9][A-Za-z0-9 _#\-\.\(\)]{2,60})", name_slice)
        if m:
            name = m.group(1).decode("latin1", errors="ignore").strip()
        if not name:
            name = f"Region {idx + 1}"

        regions.append(
            AudioRegion(
                index=idx,
                name=name,
                file_ref=file_ref,
                position_ticks=pos_ticks,
                length_ticks=len_ticks,
                digest=hashlib.sha256(block[:240]).hexdigest()[:12],
            )
        )

    return regions
