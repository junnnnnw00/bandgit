"""Tests for audio bounce metrics (LUFS/EQ/stereo width) and built-in Web Diff API."""

from __future__ import annotations

import json
import math
import struct
import wave
from pathlib import Path

from bandgit.audio import analyze_audio_file, compare_audio_metrics
from bandgit.repo import BandRepo
from bandgit.web.server import BandGitWebApp
from tests.test_repo import make_synthetic_band


def write_test_wav(path: Path, freq_l: float = 440.0, freq_r: float = 440.0, amp: float = 0.5) -> Path:
    sr = 44100
    dur = 1.0
    n = int(sr * dur)
    frames = bytearray()
    for i in range(n):
        t = i / sr
        l_val = int(max(-1.0, min(1.0, amp * math.sin(2 * math.pi * freq_l * t))) * 32767)
        r_val = int(max(-1.0, min(1.0, amp * math.sin(2 * math.pi * freq_r * t))) * 32767)
        frames += struct.pack("<hh", l_val, r_val)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))
    return path


def test_audio_metrics_and_ab_comparison(tmp_path: Path) -> None:
    wav_a = write_test_wav(tmp_path / "mix_a.wav", freq_l=220.0, freq_r=220.0, amp=0.25)
    wav_b = write_test_wav(tmp_path / "mix_b.wav", freq_l=440.0, freq_r=880.0, amp=0.6)

    ma = analyze_audio_file(wav_a)
    mb = analyze_audio_file(wav_b)
    assert ma.duration_s == 1.0
    assert ma.stereo_width == 0.0
    assert mb.stereo_width is not None and mb.stereo_width > 0.3
    assert len(ma.waveform_peaks) == 120

    cmp = compare_audio_metrics(ma, mb)
    assert cmp is not None
    assert cmp["deltas"]["rms_dbfs"] > 5.0


def test_web_app_api_endpoints(tmp_path: Path) -> None:
    band = make_synthetic_band(tmp_path / "webtest.band", vol_byte=127)
    wav1 = write_test_wav(tmp_path / "v1.wav", amp=0.3)
    wav2 = write_test_wav(tmp_path / "v2.wav", amp=0.6)

    repo, c1 = BandRepo.init(band, message="v1", bounce_path=wav1)
    assert c1 is not None
    make_synthetic_band(band, vol_byte=100)
    c2 = repo.snapshot(message="v2", bounce_path=wav2)
    assert c2 is not None

    app = BandGitWebApp(repo)

    code, ctype, html = app.handle_get("/")
    assert code == 200 and "text/html" in ctype and b"bandgit" in html

    code, _, raw = app.handle_get("/api/status")
    assert code == 200
    assert json.loads(raw)["project_name"] == "webtest"

    code, _, raw = app.handle_get("/api/commits")
    assert code == 200
    commits = json.loads(raw)["commits"]
    assert len(commits) == 2 and commits[0]["has_bounce"] is True

    code, _, raw = app.handle_get(f"/api/diff?a={c1.id}&b={c2.id}")
    assert code == 200
    diff = json.loads(raw)
    assert diff["has_changes"] is True
    assert diff["audio_diff"] is not None

    code, ctype, audio_bytes = app.handle_get(f"/api/bounce/{c2.id}")
    assert code == 200 and audio_bytes.startswith(b"RIFF")

    # Test POST lock & unlock
    code, _, raw = app.handle_post("/api/lock", {"message": "Mixing"})
    assert code == 200 and json.loads(raw)["ok"] is True
    code, _, raw = app.handle_post("/api/unlock", {})
    assert code == 200 and json.loads(raw)["ok"] is True
