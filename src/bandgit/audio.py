"""Audio bounce analysis & A/B comparison metrics for GarageBand versions.

Computes objective mix metrics for attached bounces (`.wav`, `.m4a`, `.aif`, `.mp3`):
  - Duration (seconds)
  - Integrated LUFS & Loudness Range (LRA) & True Peak (dBTP) via `ffmpeg ebur128`
    (with pure-Python/numpy RMS & peak fallback when ffmpeg is unavailable)
  - 3-band spectral energy (Low 20-250 Hz, Mid 250-4000 Hz, High 4000-20000 Hz in dBFS)
  - Stereo width (0.0 = mono, 1.0 = wide) & L/R phase correlation (-1.0..+1.0)
  - Downsampled waveform peaks (120 bars) for instant rendering in the Web UI / HUD
"""

from __future__ import annotations

import math
import re
import shutil
import struct
import subprocess
import tempfile
import wave
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

try:
    import numpy as np  # type: ignore
except ImportError:  # pragma: no cover
    np = None  # type: ignore


@dataclass
class AudioMetrics:
    filename: str
    duration_s: float = 0.0
    sample_rate: int = 44100
    channels: int = 2
    integrated_lufs: float | None = None
    loudness_range_lu: float | None = None
    true_peak_dbtp: float | None = None
    rms_dbfs: float | None = None
    peak_dbfs: float | None = None
    band_low_db: float | None = None  # 20 - 250 Hz
    band_mid_db: float | None = None  # 250 - 4000 Hz
    band_high_db: float | None = None  # 4000 - 20000 Hz
    stereo_width: float | None = None  # 0..1 (S / (M + S))
    phase_correlation: float | None = None  # -1..+1
    waveform_peaks: list[float] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "AudioMetrics | None":
        if not data:
            return None
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


def find_ffmpeg() -> str | None:
    for cand in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", shutil.which("ffmpeg")):
        if cand and Path(cand).is_file():
            return str(cand)
    return None


def analyze_audio_file(path: Path) -> AudioMetrics:
    """Analyze a bounce audio file (WAV, M4A, AIF, MP3) and return AudioMetrics."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"Audio file not found: {path}")

    metrics = AudioMetrics(filename=path.name)
    ffmpeg = find_ffmpeg()

    # 1. ITU-R BS.1770-4 Integrated LUFS + True Peak via ffmpeg ebur128
    if ffmpeg:
        _run_ffmpeg_ebur128(ffmpeg, path, metrics)

    # 2. Decode to PCM WAV (if needed) for spectral bands, stereo width & waveform peaks
    tmp_wav: Path | None = None
    wav_path = path
    try:
        if path.suffix.lower() != ".wav":
            if ffmpeg:
                fd, tmp_name = tempfile.mkstemp(suffix=".wav", prefix="bandgit_an_")
                import os
                os.close(fd)
                tmp_wav = Path(tmp_name)
                subprocess.run(
                    [
                        ffmpeg,
                        "-y",
                        "-v",
                        "error",
                        "-i",
                        str(path),
                        "-acodec",
                        "pcm_s16le",
                        "-ar",
                        "44100",
                        str(tmp_wav),
                    ],
                    capture_output=True,
                    check=True,
                    timeout=120,
                )
                wav_path = tmp_wav
            else:
                return metrics

        _analyze_wav_pcm(wav_path, metrics)
    finally:
        if tmp_wav and tmp_wav.exists():
            try:
                tmp_wav.unlink()
            except OSError:
                pass

    return metrics


def _run_ffmpeg_ebur128(ffmpeg: str, path: Path, metrics: AudioMetrics) -> None:
    try:
        res = subprocess.run(
            [
                ffmpeg,
                "-nostats",
                "-i",
                str(path),
                "-filter_complex",
                "ebur128=peak=true",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        stderr = res.stderr
        # Parse summary block at end of ebur128 output
        summary_idx = stderr.rfind("Summary:")
        tail = stderr[summary_idx:] if summary_idx != -1 else stderr

        m_i = re.search(r"\bI:\s*(-?\d+(?:\.\d+)?)\s*LUFS", tail)
        if m_i:
            metrics.integrated_lufs = round(float(m_i.group(1)), 2)

        m_lra = re.search(r"\bLRA:\s*(-?\d+(?:\.\d+)?)\s*LU", tail)
        if m_lra:
            metrics.loudness_range_lu = round(float(m_lra.group(1)), 2)

        m_tp = re.search(r"Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", tail)
        if m_tp:
            metrics.true_peak_dbtp = round(float(m_tp.group(1)), 2)
    except Exception:
        pass


def _analyze_wav_pcm(wav_path: Path, metrics: AudioMetrics) -> None:
    try:
        with wave.open(str(wav_path), "rb") as wf:
            n_ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            n_frames = wf.getnframes()
            metrics.channels = n_ch
            metrics.sample_rate = sr
            metrics.duration_s = round(n_frames / float(sr), 2) if sr > 0 else 0.0
            if n_frames == 0:
                return

            # Read raw PCM (cap analysis buffer at ~180s to stay super fast)
            max_frames = min(n_frames, sr * 180)
            raw = wf.readframes(max_frames)
    except Exception:
        return

    if np is not None:
        _analyze_pcm_numpy(raw, sw, n_ch, sr, metrics)
    else:
        _analyze_pcm_pure_python(raw, sw, n_ch, metrics)


def _analyze_pcm_numpy(
    raw: bytes, sw: int, n_ch: int, sr: int, metrics: AudioMetrics
) -> None:
    if sw == 2:
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 3:
        # 24-bit little-endian PCM
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        vals = (
            b[:, 0].astype(np.int32)
            | (b[:, 1].astype(np.int32) << 8)
            | (b[:, 2].astype(np.int32) << 16)
        )
        vals = np.where(vals >= 0x800000, vals - 0x1000000, vals)
        samples = vals.astype(np.float32) / 8388608.0
    elif sw == 4:
        samples = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        return

    frames = samples.reshape(-1, n_ch)
    eps = 1e-12

    peak = float(np.max(np.abs(frames)))
    rms = float(np.sqrt(np.mean(frames * frames)))
    metrics.peak_dbfs = round(20.0 * math.log10(max(peak, eps)), 2)
    metrics.rms_dbfs = round(20.0 * math.log10(max(rms, eps)), 2)
    if metrics.integrated_lufs is None:
        # Approximate loudness if ffmpeg wasn't available
        metrics.integrated_lufs = round(metrics.rms_dbfs - 0.7, 2)

    # Stereo width & phase correlation
    if n_ch >= 2:
        left = frames[:, 0]
        right = frames[:, 1]
        mid = 0.5 * (left + right)
        side = 0.5 * (left - right)
        mid_rms = float(np.sqrt(np.mean(mid * mid)))
        side_rms = float(np.sqrt(np.mean(side * side)))
        denom = mid_rms + side_rms
        metrics.stereo_width = round(side_rms / denom, 3) if denom > eps else 0.0
        l_norm = float(np.sqrt(np.mean(left * left)))
        r_norm = float(np.sqrt(np.mean(right * right)))
        if l_norm > eps and r_norm > eps:
            corr = float(np.mean(left * right) / (l_norm * r_norm))
            metrics.phase_correlation = round(max(-1.0, min(1.0, corr)), 3)
        else:
            metrics.phase_correlation = 1.0
        mono = mid
    else:
        metrics.stereo_width = 0.0
        metrics.phase_correlation = 1.0
        mono = frames[:, 0]

    # 3-band spectral energy (averaged over Hann-windowed FFT frames)
    fft_size = 4096
    hop = max(fft_size, len(mono) // 64)
    window = np.hanning(fft_size).astype(np.float32)
    win_norm = float(np.sum(window * window))
    freqs = np.fft.rfftfreq(fft_size, d=1.0 / sr)
    low_mask = (freqs >= 20.0) & (freqs < 250.0)
    mid_mask = (freqs >= 250.0) & (freqs < 4000.0)
    high_mask = (freqs >= 4000.0) & (freqs <= 20000.0)

    low_acc = mid_acc = high_acc = 0.0
    count = 0
    for start in range(0, max(1, len(mono) - fft_size), hop):
        seg = mono[start : start + fft_size]
        if len(seg) < fft_size:
            seg = np.pad(seg, (0, fft_size - len(seg)))
        spec = np.abs(np.fft.rfft(seg * window)) ** 2 / (fft_size * win_norm)
        low_acc += float(np.sum(spec[low_mask]))
        mid_acc += float(np.sum(spec[mid_mask]))
        high_acc += float(np.sum(spec[high_mask]))
        count += 1
    if count > 0:
        metrics.band_low_db = round(10.0 * math.log10(max(low_acc / count, eps)), 2)
        metrics.band_mid_db = round(10.0 * math.log10(max(mid_acc / count, eps)), 2)
        metrics.band_high_db = round(10.0 * math.log10(max(high_acc / count, eps)), 2)

    # 120-bar waveform peaks for Web UI / HUD
    n_bars = 120
    if len(mono) >= n_bars:
        trimmed = mono[: (len(mono) // n_bars) * n_bars].reshape(n_bars, -1)
        bars = np.max(np.abs(trimmed), axis=1)
        metrics.waveform_peaks = [round(float(x), 3) for x in bars]


def _analyze_pcm_pure_python(
    raw: bytes, sw: int, n_ch: int, metrics: AudioMetrics
) -> None:
    if sw != 2:
        return
    step = max(2 * n_ch, (len(raw) // (2 * n_ch * 10000)) * 2 * n_ch)
    sq_sum = 0.0
    peak = 0.0
    n = 0
    for off in range(0, len(raw) - 1, step):
        val = struct.unpack_from("<h", raw, off)[0] / 32768.0
        a = abs(val)
        if a > peak:
            peak = a
        sq_sum += val * val
        n += 1
    if n > 0:
        rms = math.sqrt(sq_sum / n)
        metrics.peak_dbfs = round(20.0 * math.log10(max(peak, 1e-12)), 2)
        metrics.rms_dbfs = round(20.0 * math.log10(max(rms, 1e-12)), 2)


def compare_audio_metrics(
    a: AudioMetrics | None, b: AudioMetrics | None
) -> dict[str, Any] | None:
    """Compute delta metrics between two audio bounces (B minus A)."""
    if a is None or b is None:
        return None

    def _delta(va: float | None, vb: float | None) -> float | None:
        if va is None or vb is None:
            return None
        return round(vb - va, 2)

    return {
        "a": a.to_dict(),
        "b": b.to_dict(),
        "deltas": {
            "duration_s": _delta(a.duration_s, b.duration_s),
            "integrated_lufs": _delta(a.integrated_lufs, b.integrated_lufs),
            "true_peak_dbtp": _delta(a.true_peak_dbtp, b.true_peak_dbtp),
            "rms_dbfs": _delta(a.rms_dbfs, b.rms_dbfs),
            "band_low_db": _delta(a.band_low_db, b.band_low_db),
            "band_mid_db": _delta(a.band_mid_db, b.band_mid_db),
            "band_high_db": _delta(a.band_high_db, b.band_high_db),
            "stereo_width": _delta(a.stereo_width, b.stereo_width),
            "phase_correlation": _delta(a.phase_correlation, b.phase_correlation),
        },
    }
