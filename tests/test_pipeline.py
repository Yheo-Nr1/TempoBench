"""Public CLI contracts for a complete sweep, its exit code and its artifacts."""

from __future__ import annotations

import hashlib
import json
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from tembench.cli import app
from tembench.manifest import COMPARISON_FILES, RAW_FILES, REPORT_FILES, verify_manifest
from tembench.runner import TrialResult

COMMAND = """{python} -c "print('TEMPOBENCH_MS: {n}')" """


def _args(tmp_path: Path, cmd: str = COMMAND, *, grid: dict | None = None) -> list[str]:
    path = tmp_path / "test.yml"
    path.write_text(yaml.safe_dump({
        "benchmarks": [{"name": "a", "cmd": cmd, "env": {"HIDDEN_TEST_VALUE": "private value"}}],
        "grid": {"n": [1, 2, 4]} if grid is None else grid,
        "limits": {"timeout_sec": 1, "warmups": 0, "repeats": 1, "metric": "reported", "shuffle": False},
    }), encoding="utf-8")
    return ["pipeline", "--config", str(path), "--out-dir", str(tmp_path / "out")]


def _verify(out: Path, *flags: str):
    return CliRunner().invoke(app, ["verify", "--manifest", str(out / "manifest.json"), *flags])


def test_plan_pipeline_and_verify_moved_bundle(tmp_path: Path):
    args = _args(tmp_path)
    filters = ["--where", "n=1", "--where", "n=4", "--bench", "a", "--seed", "27"]
    runner = CliRunner()
    plan = runner.invoke(app, ["plan", *args[1:3], *filters, "--json"])
    assert plan.exit_code == 0, plan.output
    result = runner.invoke(app, [*args, *filters])
    assert result.exit_code == 0, result.output
    out = (tmp_path / "out").rename(tmp_path / "download")
    data = verify_manifest(out / "manifest.json")
    assert data["passed"] and data["schema_version"] == 1
    assert data["planned_trials"] == json.loads(plan.output)["trials"] == 2
    assert data["seed"] == 27 and data["statuses"] == {"ok": 2}
    assert data["configurations"] == 2 and data["time_sources"] == {"reported": 2}
    assert sum(data["fit_confidence"].values()) == 1
    assert "private value" not in json.dumps(data)
    assert set(data["artifacts"]) == RAW_FILES | REPORT_FILES | {"fits.csv"}
    for name, metadata in data["artifacts"].items():
        contents = (out / name).read_bytes()
        assert metadata == {"bytes": len(contents), "sha256": hashlib.sha256(contents).hexdigest()}
    assert _verify(out, "--require-passed").exit_code == 0
    data["statuses"] = {"ok": 1, "failed": 1}
    (out / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
    assert _verify(out, "--require-passed").exit_code == 1


def test_recover_an_interruption_and_refresh_reports_without_rerunning_completed_trials(tmp_path: Path):
    args = _args(tmp_path)
    out = tmp_path / "out"
    runner = CliRunner()
    assert runner.invoke(app, ["run", *args[1:]]).exit_code == 0
    log = out / "runs.jsonl"
    first_line = log.read_bytes().splitlines(keepends=True)[0]
    log.write_bytes(first_line)
    result = runner.invoke(app, [*args, "--resume"])
    assert result.exit_code == 0, result.output
    data = verify_manifest(out / "manifest.json")
    assert data["reused_trials"] == 1 and data["statuses"] == {"ok": 3}
    assert "resumed 1 time" in (out / "report.html").read_text(encoding="utf-8")
    before = log.read_bytes()
    assert before.startswith(first_line)
    assert len(before.splitlines()) == 3
    (out / "report.html").unlink()
    result = runner.invoke(app, [*args, "--resume", "--complexity-strategy", "strict"])
    assert result.exit_code == 0, result.output
    assert verify_manifest(out / "manifest.json")["reused_trials"] == 3
    assert log.read_bytes() == before


def test_regression_publishes_all_evidence_and_respects_new_threshold_on_resume(tmp_path: Path):
    args = _args(tmp_path)
    out = tmp_path / "out"
    baseline = tmp_path / "summary.csv"
    baseline.write_text("bench,n,time_ms_median,time_source\na,1,1,reported\na,2,2,reported\na,4,2,reported\n", encoding="utf-8")
    args.extend(["--baseline", str(baseline)])
    runner = CliRunner()
    result = runner.invoke(app, args)
    assert result.exit_code == 1 and "1 regression" in result.output, result.output
    data = verify_manifest(out / "manifest.json")
    assert not data["passed"] and data["comparison"]["regressions"] == 1
    assert COMPARISON_FILES.issubset(data["artifacts"])
    assert data["baseline_sha256"] == hashlib.sha256(baseline.read_bytes()).hexdigest()
    assert ET.parse(out / "comparison.xml").getroot().get("failures") == "1"
    assert _verify(out).exit_code == 0 and _verify(out, "--require-passed").exit_code == 1
    result = runner.invoke(app, [*args, "--resume", "--threshold", "100"])
    assert result.exit_code == 0, result.output
    passed = verify_manifest(out / "manifest.json")
    assert passed["passed"] and passed["reused_trials"] == 3
    assert passed["threshold_pct"] == 100
    assert json.loads((out / "comparison.json").read_text(encoding="utf-8"))["passed"]
    assert ET.parse(out / "comparison.xml").getroot().get("failures") == "0"
    assert "would become stale" in runner.invoke(app, [*args[:-2], "--resume"]).output
    passed["comparison"]["regressions"] = 1
    (out / "manifest.json").write_text(json.dumps(passed), encoding="utf-8")
    assert "contains regressions" in _verify(out, "--require-passed").output


def test_an_unusable_comparison_keeps_the_timing_report(tmp_path: Path):
    args = _args(tmp_path)
    baseline = tmp_path / "ambiguous.csv"
    baseline.write_text("n,time_ms_median\n1,2\n1,3\n", encoding="utf-8")
    result = CliRunner().invoke(app, [*args, "--baseline", str(baseline)])
    assert result.exit_code == 1 and "Comparison failed" in result.output, result.output
    data = verify_manifest(tmp_path / "out" / "manifest.json")
    assert not data["passed"] and data["comparison"] is None
    assert REPORT_FILES.issubset(data["artifacts"]) and COMPARISON_FILES.isdisjoint(data["artifacts"])


def test_partial_failure_keeps_successes_and_failed_rows(tmp_path: Path):
    args = _args(tmp_path, """{python} -c "print('TEMPOBENCH_MS: {n}'); exit(int({n} == 2))" """)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1, result.output
    data = verify_manifest(tmp_path / "out" / "manifest.json")
    assert not data["passed"] and data["statuses"] == {"ok": 2, "failed": 1}
    assert data["configurations"] == 3 and data["time_sources"] == {"reported": 2}
    assert "report.html" in data["artifacts"]


def test_complete_failure_keeps_diagnostics_only(tmp_path: Path):
    args = _args(tmp_path, "no-such-tembench-command {n}")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1 and "No usable trial timings" in result.output, result.output
    data = verify_manifest(tmp_path / "out" / "manifest.json")
    assert not data["passed"] and set(data["artifacts"]) == RAW_FILES
    assert data["configurations"] == 0


def test_strict_on_resume_includes_previous_timeouts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def fake_run(cmd: str, *args, **kwargs):
        if "MS: 2" in cmd:
            return TrialResult(ts="now", status="timeout", wall_ms=1000.0)
        return TrialResult(ts="now", status="ok", wall_ms=5.0, reported_ms=2.0, rc=0)

    monkeypatch.setattr("tembench.runner.grid.run_once", fake_run)
    args = _args(tmp_path)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    strict = CliRunner().invoke(app, [*args, "--strict", "--resume"])
    assert strict.exit_code == 1 and "1 timed out" in strict.output, strict.output
    assert verify_manifest(tmp_path / "out" / "manifest.json")["reused_trials"] == 3


def test_no_numeric_axis_still_produces_a_report(tmp_path: Path):
    args = _args(tmp_path, """{python} -c "print('TEMPOBENCH_MS: 1')" {kind} """, grid={"kind": ["small", "large"]})
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    data = verify_manifest(tmp_path / "out" / "manifest.json")
    assert data["fit_confidence"] == {} and set(data["artifacts"]) == RAW_FILES | REPORT_FILES


@pytest.mark.parametrize("threshold", ["nan", "inf", "-1"])
def test_bad_options_do_not_launch_a_sweep(tmp_path: Path, threshold: str):
    args = _args(tmp_path)
    baseline = tmp_path / "baseline.csv"
    baseline.write_text("n,time_ms_median\n1,1\n", encoding="utf-8")
    result = CliRunner().invoke(app, [*args, "--baseline", str(baseline), "--threshold", threshold])
    assert result.exit_code != 0 and not (tmp_path / "out").exists()


def test_refuse_input_collisions_and_unrequested_replacement(tmp_path: Path):
    args = _args(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    summary = out / "summary.csv"
    original = "n,time_ms_median\n1,1\n"
    summary.write_text(original, encoding="utf-8")
    runner = CliRunner()
    assert "already exists" in runner.invoke(app, args).output
    result = runner.invoke(app, [*args, "--baseline", str(summary), "--resume"])
    assert result.exit_code == 1 and "overwrite an input" in result.output
    assert summary.read_text(encoding="utf-8") == original
    assert not (out / "runs.jsonl").exists()


def test_verify_detects_multiple_changes_including_same_size_edits(tmp_path: Path):
    args = _args(tmp_path)
    assert CliRunner().invoke(app, args).exit_code == 0
    out = tmp_path / "out"
    report = out / "report.html"
    report.write_bytes(b"!" + report.read_bytes()[1:])
    (out / "summary.csv").unlink()
    result = _verify(out)
    assert result.exit_code == 1 and "report.html" in result.output and "summary.csv" in result.output
    shutil.copyfile(out / "runs.jsonl", out / "summary.csv")
    assert _verify(out).exit_code == 1


@pytest.mark.parametrize("change", ["schema", "traversal", "symlink", "empty", "outcome", "duplicate"])
def test_verify_rejects_bad_manifests_and_links(tmp_path: Path, change: str):
    out = tmp_path / "out"
    out.mkdir()
    entry = {"bytes": 0, "sha256": hashlib.sha256(b"").hexdigest()}
    files = {f: entry for f in RAW_FILES}
    for name in files:
        (out / name).touch()
    data: dict = {"schema_version": 1, "passed": False, "failures": ["no timings"], "artifacts": files}
    if change == "schema":
        data["schema_version"] = 2
    elif change == "traversal":
        (tmp_path / "external").touch()
        files["../external"] = entry
    elif change == "symlink":
        (out / "runs.jsonl").unlink()
        (out / "runs.jsonl").symlink_to(out / "provenance.json")
    elif change == "empty":
        files.clear()
    elif change == "outcome":
        data["passed"] = True
    payload = json.dumps(data)
    if change == "duplicate":
        payload = '{"schema_version": 1, ' + payload[1:]
    (out / "manifest.json").write_text(payload, encoding="utf-8")
    assert _verify(out).exit_code == 1


def test_failed_recomparison_cannot_publish_old_green_results(tmp_path: Path):
    args = _args(tmp_path)
    out = tmp_path / "out"
    baseline = tmp_path / "base.csv"
    original = "n,time_ms_median\n1,2\n2,3\n4,5\n"
    baseline.write_text(original, encoding="utf-8")
    runner = CliRunner()
    args.extend(["--baseline", str(baseline)])
    initial = runner.invoke(app, args)
    assert initial.exit_code == 0, initial.output
    previous = (out / "comparison.json").read_bytes()
    baseline.write_text(original + "1,3\n", encoding="utf-8")
    result = runner.invoke(app, [*args, "--resume"])
    assert result.exit_code == 1, result.output
    data = verify_manifest(out / "manifest.json")
    assert data["comparison"] is None and data["passed"] is False
    assert not any((out / name).exists() for name in COMPARISON_FILES)
    archived = out / data["archived_directory"]
    assert (archived / "comparison.json").read_bytes() == previous
    (out / "comparison.json").write_bytes(previous)
    with pytest.raises(ValueError, match="not listed"):
        verify_manifest(out / "manifest.json")


def test_numeric_string_series_share_the_report_type_inference(tmp_path: Path):
    args = _args(tmp_path, grid={"n": [1, 2], "impl": ["01", "02"]})
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert sum(verify_manifest(tmp_path / "out" / "manifest.json")["fit_confidence"].values()) == 2


@pytest.mark.parametrize("value", ["-1", "inf", "unknown"])
def test_invalid_baseline_durations_stop_before_launch(tmp_path: Path, value: str):
    args = _args(tmp_path)
    baseline = tmp_path / "bad.csv"
    baseline.write_text(f"n,time_ms_median\n1,{value}\n", encoding="utf-8")
    result = CliRunner().invoke(app, [*args, "--baseline", str(baseline)])
    assert result.exit_code == 1 and not (tmp_path / "out").exists()
