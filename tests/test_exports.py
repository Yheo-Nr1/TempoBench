"""The CI exports must agree with the comparison's exit code and each other."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from tembench.cli import app
from tembench.reporting.comparison import MISSING_CURRENT, NO_TIMING, SOURCE_CHANGED
from tembench.reporting.exports import write_comparison_outputs


def _mixed(tmp_path: Path) -> tuple[Path, Path]:
    header = "bench,vertices,time_ms_median,time_source,wall_ms_median\n"
    current, baseline = tmp_path / "current.csv", tmp_path / "baseline.csv"
    baseline.write_text(
        header + "NA,1,100,reported,101\nNA,2,1,reported,100\nNA,3,1,reported,\n"
        "NA,4,0,reported,1\nNA,5,0,reported,1\nNA,6,3,wall,3\nNA,7,4,wall,4\nNA,8,,,\n",
        encoding="utf-8",
    )
    current.write_text(
        header + "NA,1,105.001,reported,110\nNA,2,80,wall,80\nNA,3,80,wall,80\n"
        "NA,4,2,reported,4\nNA,5,0,reported,1\nNA,7,,,\nNA,8,,,\nNA,9,10,wall,10\n",
        encoding="utf-8",
    )
    return current, baseline


def test_regressions_still_write_all_ci_artifacts(tmp_path: Path):
    current, baseline = _mixed(tmp_path)
    out = tmp_path / "ci"
    result = CliRunner().invoke(app, [
        "compare", "--current", str(current), "--baseline", str(baseline),
        "--output", str(out / "report.html"), "--output-csv", str(out / "comparison.csv"),
        "--output-json", str(out / "data/comparison.json"), "--output-markdown", str(out / "summary.md"),
        "--output-junit", str(out / "tests.xml"),
    ])
    assert result.exit_code == 1
    assert "5 regression(s) detected" in result.output
    assert "5 regression(s) detected" in (out / "report.html").read_text(encoding="utf-8")
    assert pd.read_csv(out / "comparison.csv")["time_ms_median_regression"].sum() == 5

    raw = (out / "data/comparison.json").read_text(encoding="utf-8")
    assert "NaN" not in raw and "Infinity" not in raw
    data = json.loads(raw)
    assert data["schema_version"] == 1 and data["passed"] is False
    assert data["threshold_pct"] == 5
    assert data["totals"] == {
        "points": 9, "compared": 4, "regressions": 5, "improvements": 1, "unmeasured": 3, "skipped": 2,
    }
    rows = {p["keys"]["vertices"]: p for p in data["points"]}
    assert rows[1]["delta_pct"] == pytest.approx(5.001)
    assert rows[1]["regression"]
    assert rows[2] == {
        "keys": {"bench": "NA", "vertices": 2}, "metric": "wall_ms_median", "verdict": "faster",
        "regression": False, "baseline_ms": 100, "current_ms": 80, "delta_ms": -20, "delta_pct": -20,
    }
    assert rows[3]["verdict"] == SOURCE_CHANGED
    assert rows[3]["metric"] is rows[3]["delta_ms"] is rows[3]["delta_pct"] is None
    assert rows[4]["regression"] and rows[4]["delta_pct"] is None and rows[4]["delta_ms"] == 2
    assert rows[5]["verdict"] == "unchanged" and rows[5]["delta_pct"] is None
    assert rows[6]["verdict"] == MISSING_CURRENT and rows[6]["current_ms"] is None
    assert rows[7]["verdict"] == NO_TIMING
    assert rows[8]["verdict"] == "unmeasured" and rows[9]["verdict"] == "new"

    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert "5 regressions" in summary and "+5.001%" in summary and "+2 ms" in summary
    assert summary.index("Missing") < summary.index("Slower") < summary.index("Faster")
    suite = ET.parse(out / "tests.xml").getroot()
    assert suite.tag == "testsuite"
    assert suite.get("tests") == "9" and suite.get("failures") == "5" and suite.get("skipped") == "2"
    assert len(suite.findall("testcase/failure")) == 5
    assert len(suite.findall("testcase/skipped")) == 2
    failure = suite.find("testcase[@name='bench=NA, vertices=1']/failure")
    assert failure is not None and "+5.001%" in failure.get("message", "")
    assert "no trial succeeded" in suite.findtext("testcase[@name='bench=NA, vertices=7']/failure", "")


def test_passing_custom_threshold_and_legacy_wall_metric(tmp_path: Path):
    current, baseline = tmp_path / "cur.csv", tmp_path / "base.csv"
    current.write_text("n,wall_ms_mean\n1,110\n", encoding="utf-8")
    baseline.write_text("n,wall_ms_mean\n1,100\n", encoding="utf-8")
    output, summary = tmp_path / "out.json", tmp_path / "out.md"
    result = CliRunner().invoke(app, [
        "compare", "--current", str(current), "--baseline", str(baseline), "--threshold", "10",
        "--output", str(tmp_path / "out.html"), "--output-json", str(output), "--output-markdown", str(summary),
    ])
    assert result.exit_code == 0, result.output
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["passed"] and data["threshold_pct"] == 10
    assert data["points"][0]["metric"] == "wall_ms_mean"
    assert "Passed" in summary.read_text(encoding="utf-8")


def test_markdown_and_junit_handle_arbitrary_grid_text(tmp_path: Path):
    label = "Café | [link](x) <b> & @team\n## heading\x01"
    current, baseline = tmp_path / "cur.csv", tmp_path / "base.csv"
    for path, duration in [(current, 2), (baseline, 1)]:
        pd.DataFrame({"algo": [label], "time_ms_mean": [duration]}).to_csv(path, index=False)
    summary, junit = tmp_path / "out.md", tmp_path / "out.xml"
    write_comparison_outputs(current, baseline, output=tmp_path / "out.html", output_markdown=summary, output_junit=junit)
    text = summary.read_text(encoding="utf-8")
    assert "Café" in text and "\\|" in text and "&lt;b&gt;" in text
    assert "[link]" not in text and "@team" not in text and "\n## heading" not in text
    case = ET.parse(junit).find("testcase")
    assert case is not None and "Café | [link](x) <b> & @team" in case.get("name", "")


def test_missing_and_nonfinite_grid_labels_and_staged_paths(tmp_path: Path):
    staged = tmp_path / "temporary-summary.csv"
    staged.write_text("bench,limit,time_ms_median\nb,,2\nb,inf,1\n", encoding="utf-8")
    page, data = tmp_path / "comparison.html", tmp_path / "comparison.json"
    write_comparison_outputs(
        staged, staged, output=page, output_json=data,
        current_name="current/summary.csv", baseline_name="reference/summary.csv",
    )
    html = page.read_text(encoding="utf-8")
    assert "current/summary.csv against baseline reference/summary.csv" in html
    assert "temporary-summary.csv" not in html
    points = json.loads(data.read_text(encoding="utf-8"))["points"]
    assert {p["keys"]["limit"] for p in points} == {None, "inf"}


def test_markdown_caps_rows_and_orders_by_slowdown(tmp_path: Path):
    current, baseline = tmp_path / "cur.csv", tmp_path / "base.csv"
    for path, duration in [(current, list(range(2, 14))), (baseline, [1] * 12)]:
        pd.DataFrame({"n": range(12), "time_ms_median": duration}).to_csv(path, index=False)
    summary = tmp_path / "out.md"
    _, tally = write_comparison_outputs(current, baseline, output=tmp_path / "out.html", output_markdown=summary)
    assert tally["regressions"] == 12
    text = summary.read_text(encoding="utf-8")
    assert "Showing 10 of 12" in text
    assert text.index("n=11") < text.index("n=10")
    assert "n=0 " not in text


@pytest.mark.parametrize("target", ["base", "report", "directory"])
def test_conflicting_outputs_fail_before_any_writes(tmp_path: Path, target: str):
    current, baseline = _mixed(tmp_path)
    original = baseline.read_bytes()
    output = tmp_path / "out.html"
    destination = {"base": baseline, "report": output, "directory": tmp_path}[target]
    with pytest.raises(ValueError):
        write_comparison_outputs(current, baseline, output=output, output_json=destination)
    assert baseline.read_bytes() == original
    assert not output.exists()
