"""End-to-end CLI smoke tests using Click's CliRunner."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from bandgit.cli import main
from tests.test_repo import make_synthetic_band


def test_cli_end_to_end(tmp_path: Path) -> None:
    runner = CliRunner()
    band = make_synthetic_band(tmp_path / "demo.band", bpm=120.0, vol_byte=127)

    r = runner.invoke(main, ["init", str(band), "-m", "Initial"])
    assert r.exit_code == 0, r.output
    assert "Initialized bandgit repository" in r.output

    r = runner.invoke(main, ["inspect", str(band)])
    assert r.exit_code == 0, r.output
    assert "Lead Vocal" in r.output

    make_synthetic_band(band, bpm=125.0, vol_byte=100)
    r = runner.invoke(main, ["diff", "-p", str(band)])
    assert r.exit_code == 0, r.output
    assert "Lead Vocal" in r.output
    assert "127" in r.output and "100" in r.output

    r = runner.invoke(main, ["snap", "-p", str(band), "-m", "Lowered vocal"])
    assert r.exit_code == 0, r.output
    assert "Snapshot" in r.output

    r = runner.invoke(main, ["log", "-p", str(band)])
    assert r.exit_code == 0, r.output
    assert "Lowered vocal" in r.output

    r = runner.invoke(main, ["branch", "vocal-alt", "-c", "-p", str(band)])
    assert r.exit_code == 0, r.output

    r = runner.invoke(main, ["lock", "-p", str(band), "-m", "Mixing"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(main, ["locks", "-p", str(band)])
    assert r.exit_code == 0, r.output
    assert "Mixing" in r.output
    r = runner.invoke(main, ["unlock", "-p", str(band)])
    assert r.exit_code == 0, r.output

    r = runner.invoke(main, ["undo", "-p", str(band)])
    assert r.exit_code == 0, r.output
    assert "Rolled back" in r.output
