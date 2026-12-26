"""Portable HTML export and optional-dependency handling."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tembench.cli import app
from tembench.reporting.resources import offline_vega_bundle


@pytest.mark.parametrize("command", ["report", "dashboard", "plot", "memory", "heatmap", "compare"])
def test_offline_export_embeds_one_renderer_for_the_page(tmp_path: Path, command: str):
    pytest.importorskip("vl_convert")
    path = tmp_path / "summary.csv"
    path.write_text("n,impl,time_ms_median,peak_rss_mb_median\n1,a,1,1\n2,a,2,2\n")
    args = ["--current", str(path), "--baseline", str(path)] if command == "compare" else ["--summary", str(path)]
    output = tmp_path / "offline.html"
    result = CliRunner().invoke(app, [command, *args, "--output", str(output), "--offline"])
    assert result.exit_code == 0, result.output
    page = output.read_text(encoding="utf-8")
    assert '<script src=' not in page
    assert page.count(offline_vega_bundle()) == 1
    assert 'id="tb-chart-specs"' in page


def test_missing_renderer_gives_install_hint_without_writing_a_page(tmp_path: Path, monkeypatch):
    offline_vega_bundle.cache_clear()
    monkeypatch.setitem(sys.modules, "vl_convert", None)
    path = tmp_path / "summary.csv"
    path.write_text("n,time_ms_median\n1,2\n")
    output = tmp_path / "offline.html"
    result = CliRunner().invoke(app, ["report", "--summary", str(path), "--output", str(output), "--offline"])
    assert result.exit_code != 0
    assert ".[offline]" in result.output
    assert not output.exists()
