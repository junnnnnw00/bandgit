"""Tests for GarageBand ProjectData parser & structured settings diff."""

from __future__ import annotations

from pathlib import Path

import pytest

from bandgit.parser.diff import compute_diff
from bandgit.parser.projectdata import (
    PROJECTDATA_MAGIC,
    format_pan,
    parse_projectdata,
    volume_to_db,
)

GBTEST_DIR = Path("/Users/junwoo/Movies/mole-reel-template/REEL_KIT/claude_tmp/gbtest")


def test_volume_and_pan_helpers() -> None:
    assert volume_to_db(0) is None
    assert volume_to_db(90) == 0.0
    assert volume_to_db(127) == 6.0
    assert format_pan(64) == "C"
    assert format_pan(49) == "L15"
    assert format_pan(76) == "R12"


def test_parser_is_fault_tolerant_on_corrupt_or_unknown_bytes() -> None:
    st = parse_projectdata(b"not a valid projectdata file")
    assert st.valid_magic is False
    assert st.warnings

    st2 = parse_projectdata(PROJECTDATA_MAGIC + b"\x00" * 100)
    assert st2.valid_magic is True
    assert st2.tracks == []


@pytest.mark.skipif(not (GBTEST_DIR / "pd_1").is_file(), reason="Real GarageBand experiment fixtures not present")
def test_real_garageband_pd_volume_and_mute_diffs() -> None:
    pd1 = parse_projectdata((GBTEST_DIR / "pd_1").read_bytes())
    pd2 = parse_projectdata((GBTEST_DIR / "pd_2").read_bytes())
    pd3 = parse_projectdata((GBTEST_DIR / "pd_3").read_bytes())
    pd4 = parse_projectdata((GBTEST_DIR / "pd_4").read_bytes())

    assert pd1.valid_magic is True
    assert len(pd1.tracks) == 9
    assert len(pd1.regions) == 9

    # Verify Drum Right #48 maps to Audio 4!
    drum_r = next(t for t in pd1.tracks if t.channel_index == 4)
    assert drum_r.name == "Drum Right #48"
    assert drum_r.volume == 127
    assert drum_r.pan == 76
    assert drum_r.pan_display == "R12"
    plugin_names = [p.name for p in drum_r.plugins]
    assert "Channel EQ" in plugin_names
    assert "Compressor" in plugin_names

    # pd_2 -> pd_3: Drum Right #48 volume 127 -> 110
    d23 = compute_diff("pd_2", "pd_3", [], [], old_pd=pd2, new_pd=pd3)
    assert any(tc.track_name == "Drum Right #48" for tc in d23.track_changes)
    dr_change = next(tc for tc in d23.track_changes if tc.track_name == "Drum Right #48")
    assert dr_change.details["volume"]["old"] == 127
    assert dr_change.details["volume"]["new"] == 110

    # pd_3 -> pd_4: Mute toggled (header byte 282: 0x06 -> 0x04)
    d34 = compute_diff("pd_3", "pd_4", [], [], old_pd=pd3, new_pd=pd4)
    assert any("mute" in g.lower() for g in d34.global_changes)
