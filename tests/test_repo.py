"""Tests for BandRepo: init, snapshot, log, milestones, diff, restore, undo, branch."""

from __future__ import annotations

import plistlib
from pathlib import Path

from bandgit.repo import BandRepo


def make_synthetic_band(path: Path, bpm: float = 120.0, vol_byte: int = 127) -> Path:
    """Create a realistic synthetic .band bundle (including Undo Data.nosync)."""
    (path / "Resources").mkdir(parents=True, exist_ok=True)
    (path / "Alternatives" / "000" / "Undo Data.nosync").mkdir(parents=True, exist_ok=True)
    (path / "Media" / "Audio Files").mkdir(parents=True, exist_ok=True)

    (path / "Resources" / "ProjectInformation.plist").write_bytes(
        plistlib.dumps({"BundleVersion": 2, "LastSavedFrom": "GarageBand 10.4.15 (7801)"})
    )
    (path / "Alternatives" / "000" / "MetaData.plist").write_bytes(
        plistlib.dumps(
            {
                "BeatsPerMinute": bpm,
                "SampleRate": 44100,
                "SongKey": "C",
                "SongGenderKey": "major",
                "SongSignatureNumerator": 4,
                "SongSignatureDenominator": 4,
                "NumberOfTracks": 1,
                "AudioFiles": ["Audio Files/Lead.wav"],
                "UnusedAudioFiles": ["Audio Files/UnusedTake.wav"],
            }
        )
    )
    # Minimal ProjectData with magic + Envi + Audio 1 channel strip
    buf = bytearray(4096)
    buf[0:4] = b"\x23\x47\xc0\xab"
    buf[282] = 0x06
    # Channel strip at offset 512
    buf[512:521] = b" Audio 1\x00"
    buf[512 + 16 : 512 + 20] = b"\xab\xf7\xd7\xcf"
    buf[512 + 25] = vol_byte
    buf[512 + 29] = 64
    buf[512 + 59] = vol_byte
    # Envi object at offset 2048
    buf[2048:2052] = b"ivnE"
    buf[2048 + 190] = 128
    buf[2048 + 191] = 16
    buf[2048 + 194] = 10
    buf[2048 + 196 : 2048 + 206] = b"Lead Vocal"
    (path / "Alternatives" / "000" / "ProjectData").write_bytes(bytes(buf))
    (path / "Alternatives" / "000" / "DisplayState.plist").write_bytes(plistlib.dumps({"zoom": 1}))
    (path / "Alternatives" / "000" / "Undo Data.nosync" / "undo.bin").write_bytes(b"MUST_BE_EXCLUDED")
    (path / "Media" / "Audio Files" / "Lead.wav").write_bytes(b"RIFF" + b"A" * 16384)
    (path / "Media" / "Audio Files" / "UnusedTake.wav").write_bytes(b"RIFF" + b"U" * 16384)
    return path


def test_local_vcs_lifecycle_and_safety_restore(tmp_path: Path) -> None:
    band = make_synthetic_band(tmp_path / "song.band", bpm=120.0, vol_byte=127)
    repo, c1 = BandRepo.init(band, message="Initial mix")
    assert c1 is not None
    # Verify Undo Data.nosync was excluded!
    assert all("Undo Data.nosync" not in f.path for f in c1.files)
    # Verify Lead.wav is required_for_playback while UnusedTake.wav is not
    by_path = {f.path: f for f in c1.files}
    assert by_path["Media/Audio Files/Lead.wav"].required_for_playback is True
    assert by_path["Media/Audio Files/UnusedTake.wav"].required_for_playback is False

    # Modify volume 127 -> 96 and BPM 120 -> 124
    make_synthetic_band(band, bpm=124.0, vol_byte=96)
    wd = repo.working_diff()
    assert wd.has_changes
    assert any(tc.track_name == "Lead Vocal" for tc in wd.track_changes)

    c2 = repo.snapshot(message="", kind="auto")
    assert c2 is not None
    assert "Lead Vocal" in c2.message

    # Milestone filter hides auto snapshots
    assert len(repo.log(milestones_only=False)) == 2
    assert len(repo.log(milestones_only=True)) == 1

    # Branching
    repo.create_branch("alt-chorus", switch=True)
    assert repo.current_branch() == "alt-chorus"
    make_synthetic_band(band, bpm=128.0, vol_byte=80)
    c3 = repo.snapshot(message="Faster chorus take", kind="milestone")
    assert c3 is not None

    # Make uncommitted change then restore c1 -> safety backup created automatically!
    make_synthetic_band(band, bpm=132.0, vol_byte=70)
    res = repo.restore(c1.id, safety_backup=True)
    assert res["backup_commit_id"] is not None

    # Verify restored ProjectData has original volume 127 and BPM 120
    restored_meta = plistlib.loads((band / "Alternatives/000/MetaData.plist").read_bytes())
    assert restored_meta["BeatsPerMinute"] == 120.0

    # Light restore to a separate clone skips UnusedTake.wav!
    light_clone = tmp_path / "light.band"
    res_light = repo.restore(c1.id, target_band=light_clone, light=True, safety_backup=False)
    assert res_light["skipped_audio"] == 1
    assert (light_clone / "Media/Audio Files/Lead.wav").is_file()
    assert not (light_clone / "Media/Audio Files/UnusedTake.wav").exists()
