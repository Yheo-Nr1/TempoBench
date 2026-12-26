"""Interruption recovery and boundaries between independent sweeps."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tembench.cli import app
from tembench.config import Benchmark, Config, Limits
from tembench.placeholders import builtin_placeholders
from tembench.runner import TrialResult, run_benchmarks
from tembench.runner.resume import config_fingerprint


def _cfg(workers: int = 1) -> Config:
    return Config(
        benchmarks=[Benchmark(name="b", cmd="{python} -V {n}", env={"PASSWORD": "test-credential"})],
        grid={"n": [2, 2]},
        limits=Limits(workers=workers, warmups=0, repeats=3),
    )


def _stop(*args):
    raise KeyboardInterrupt


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_bytes().splitlines()]


@pytest.mark.parametrize("workers", [1, 2])
def test_interrupt_and_resume_partial_point_and_duplicate_axis_values(tmp_path: Path, workers: int):
    cfg = _cfg(workers)
    out = tmp_path / "runs.jsonl"
    provenance = tmp_path / "provenance.json"
    with pytest.raises(KeyboardInterrupt):
        run_benchmarks(cfg, out, seed=7, on_trial=_stop)
    assert "test-credential" not in provenance.read_text()
    original = json.loads(provenance.read_text())
    first = _rows(out)[0]
    assert first["run_id"] == original["run_id"]
    assert first["rep"] == 1
    # An otherwise complete final record does not require a newline.
    out.write_bytes(out.read_bytes().rstrip())
    callbacks: list[tuple[int, int]] = []
    reused: list[TrialResult] = []
    run_benchmarks(
        cfg, out, seed=7, resume=True, on_reuse=reused.append,
        on_trial=lambda bench, params, rep, total, result: callbacks.append((rep, total)),
    )
    rows = _rows(out)
    assert rows[0] == first
    assert len(reused) == 1 and reused[0].status == "ok"
    assert sorted(callbacks) == [(1, 3), (2, 3), (2, 3), (3, 3), (3, 3)]
    assert sorted((r["point_index"], r["rep"]) for r in rows) == [(i, rep) for i in range(2) for rep in range(1, 4)]
    snapshot = json.loads(provenance.read_text())
    assert snapshot["ts"] == original["ts"] and len(snapshot["resumes"]) == 1
    assert {r["run_id"] for r in rows} == {original["run_id"]}

    # A complete sweep performs no writes, even to the provenance history.
    before = out.read_bytes(), provenance.read_bytes()
    run_benchmarks(cfg, out, seed=7, resume=True, on_trial=_stop)
    assert before == (out.read_bytes(), provenance.read_bytes())


@pytest.mark.parametrize("workers", [1, 2])
def test_resume_builds_only_unfinished_benchmarks_and_counts_build_failures(tmp_path: Path, monkeypatch, workers: int):
    cfg = _cfg(workers)
    cfg.grid = {"n": [1]}
    cfg.benchmarks.append(Benchmark(name="unfinished", cmd="{python} -V"))
    out = tmp_path / "runs.jsonl"

    def stop_after_first_unfinished(name, *args):
        if name == "unfinished":
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_benchmarks(cfg, out, on_trial=stop_after_first_unfinished)
    builds: list[str] = []

    def fail_build(bench):
        builds.append(bench.name)
        return "build failed"

    scheduler = "serial" if workers == 1 else "parallel"
    monkeypatch.setattr(f"tembench.runner.{scheduler}.build_once", fail_build)
    run_benchmarks(cfg, out, resume=True)
    assert builds == ["unfinished"]
    assert [r["status"] for r in _rows(out)] == ["ok"] * 4 + ["error"] * 2
    run_benchmarks(cfg, out, resume=True)
    assert builds == ["unfinished"]


@pytest.mark.parametrize("workers", [1, 2])
def test_resume_preserves_pruning_after_timeout(tmp_path: Path, workers: int):
    cfg = Config(
        benchmarks=[Benchmark(name="slow", cmd='{python} -c "import time; time.sleep(2)"')],
        grid={"n": [1, 2]},
        limits=Limits(
            workers=workers, warmups=0, repeats=2, shuffle=False,
            prune_on_timeout=True, timeout_sec=0.1,
        ),
    )
    out = tmp_path / "runs.jsonl"
    with pytest.raises(KeyboardInterrupt):
        run_benchmarks(cfg, out, on_trial=_stop)
    run_benchmarks(cfg, out, resume=True)
    rows = sorted(_rows(out), key=lambda r: (r["point_index"], r["rep"]))
    assert [r["status"] for r in rows] == ["timeout", "skipped", "skipped" if workers == 1 else "timeout", "skipped"]
    run_benchmarks(cfg, out, resume=True)
    # A skip in the first repetition cannot be justified by a future timeout.
    impossible = {**rows[1], "rep": 1}
    out.write_text(json.dumps(impossible) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="preceding timeout"):
        run_benchmarks(cfg, out, resume=True)


def test_resume_refuses_changed_settings_damaged_logs_and_mixed_runs(tmp_path: Path):
    cfg = _cfg()
    out = tmp_path / "runs.jsonl"
    provenance = tmp_path / "provenance.json"
    with pytest.raises(KeyboardInterrupt):
        run_benchmarks(cfg, out, on_trial=_stop)
    original = out.read_bytes()
    snapshot = provenance.read_bytes()
    row = _rows(out)[0]
    edits: list[dict] = [
        {"params": {"n": 2.0}}, {"status": "invalid"}, {"cmd": "other"},
        {"run_id": "unrelated"}, {"wall_ms": -1}, {"attempts": "2"},
        {"point_index": 99}, {"rep": 2}, {"metric": "reported"}, {"status": "skipped"}, {"status": "timeout"},
    ]
    for damaged in [
        original + b'{"partial":',
        original + b"\xff\n",
        original + original,
        b"{}\n",
        *(json.dumps({**row, **edit}).encode() for edit in edits),
    ]:
        out.write_bytes(damaged)
        with pytest.raises(ValueError, match="line"):
            run_benchmarks(cfg, out, resume=True)
        assert out.read_bytes() == damaged and provenance.read_bytes() == snapshot
    out.write_bytes(original)
    with pytest.raises(ValueError, match="seed"):
        run_benchmarks(cfg, out, resume=True, seed=99)
    with pytest.raises(ValueError, match="retries"):
        run_benchmarks(cfg, out, resume=True, retries=2)
    with pytest.raises(ValueError, match="mutually exclusive"):
        run_benchmarks(cfg, out, resume=True, append=True)
    cfg.benchmarks[0].env["PASSWORD"] = "changed"
    with pytest.raises(ValueError, match="config"):
        run_benchmarks(cfg, out, resume=True)
    assert out.read_bytes() == original and provenance.read_bytes() == snapshot
    for invalid in [b"{}", b"\xff", b"not-json"]:
        provenance.write_bytes(invalid)
        with pytest.raises(ValueError, match="provenance.json"):
            run_benchmarks(cfg, out, resume=True)
        assert out.read_bytes() == original and provenance.read_bytes() == invalid
    provenance.unlink()
    with pytest.raises(ValueError, match="provenance.json"):
        run_benchmarks(cfg, out, resume=True)
    assert not provenance.exists()
    provenance.write_bytes(snapshot)
    run_benchmarks(cfg, out, append=True)
    with pytest.raises(ValueError, match="appended"):
        run_benchmarks(cfg, out, resume=True)


def test_cli_resume_combines_statuses_and_honors_selectors(tmp_path: Path):
    config = tmp_path / "b.yaml"
    config.write_text("""
benchmarks:
  - name: mixed
    cmd: '{python} -c "import sys; sys.exit({n})"'
  - name: excluded
    cmd: definitely-missing
grid:
  n: [1, 0, 3]
limits:
  warmups: 0
  repeats: 1
  shuffle: false
""")
    runner = CliRunner()
    args = [
        "run", "--config", str(config), "--out-dir", str(tmp_path),
        "--bench", "mixed", "--where", "n=1", "--where", "n=0", "--resume",
    ]
    out = tmp_path / "runs.jsonl"
    assert runner.invoke(app, [*args, "--allow-failures"]).exit_code == 0
    assert [r["status"] for r in _rows(out)] == ["failed", "ok"]
    out.write_bytes(out.read_bytes().splitlines(keepends=True)[0])
    result = runner.invoke(app, args)
    assert result.exit_code == 1 and "Reused 1" in result.output and "1 trial(s) failed" in result.output
    assert [r["status"] for r in _rows(out)] == ["failed", "ok"]
    prior = out.read_bytes()
    assert runner.invoke(app, [*args, "--quiet"]).exit_code == 1
    assert runner.invoke(app, [*args, "--allow-failures", "--quiet"]).exit_code == 0
    assert "mutually exclusive" in runner.invoke(app, [*args, "--append"]).output
    assert "Unknown --where" in runner.invoke(app, [*args, "--where", "n=99"]).output
    assert "Cannot resume" in runner.invoke(app, [*args, "--bench", "excluded"]).output
    assert out.read_bytes() == prior


def test_run_rejects_an_output_file_without_a_traceback(tmp_path: Path):
    out = tmp_path / "out"
    out.write_text("untouched", encoding="utf-8")
    result = CliRunner().invoke(app, ["run", "--config", "examples/quickstart.yaml", "--out-dir", str(out)])
    assert result.exit_code == 1 and "out" in result.output
    assert out.read_text(encoding="utf-8") == "untouched"


def test_worker_and_parent_agree_on_interpreter_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # A worker launched with spawn may collapse the parent's relative segments.
    # The venv executable itself must remain distinct from system Python.
    executable = tmp_path / "venv" / "bin" / "python"
    monkeypatch.setattr(sys, "executable", str(executable))
    fingerprint = config_fingerprint(_cfg(), 42, 0)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "repo" / ".." / "venv" / "bin" / "python"))
    assert builtin_placeholders()["python"] == str(executable)
    assert config_fingerprint(_cfg(), 42, 0) == fingerprint
    monkeypatch.setattr(sys, "executable", str(tmp_path / "another-venv" / "bin" / "python"))
    assert config_fingerprint(_cfg(), 42, 0) != fingerprint
