from __future__ import annotations

import json
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from tembench.cli import app
from tembench.config import Benchmark, Config, load_config
from tembench.placeholders import format_cmd
from tembench.planning import plan_sweep, select_sweep

runner = CliRunner()


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "bench.yaml"
    path.write_text(textwrap.dedent("""\
        benchmarks:
          - name: one
            cmd: "tool {n:03d} {impl}"
            build: "compile --private"
            env: {API_KEY: do-not-print}
          - name: two
            cmd: "other {n} {impl}"
        grid:
          n: [30, 20, 10]
          impl: ["two words", "a=b"]
        limits:
          timeout_sec: 1.5
          repeats: 3
          warmups: 2
          prune_on_timeout: true
    """), encoding="utf-8")
    return path


def test_select_sweep_combines_filters_without_reordering_or_mutating(config: Path):
    cfg = load_config(config)
    subset = select_sweep(
        cfg, bench=["two", "one", "two"], where=["n=10", "n=30", "impl=a=b", "n=30"]
    )
    assert [b.name for b in subset.benchmarks] == ["one", "two"]
    assert subset.grid == {"n": [30, 10], "impl": ["a=b"]}
    assert cfg.grid == {"n": [30, 20, 10], "impl": ["two words", "a=b"]}
    subset.limits.workers = 5
    assert cfg.limits.workers == 1


def test_select_sweep_matches_literal_values_and_preserves_types():
    cfg = Config([Benchmark("a", "echo {n}")], {"n": [2, "2", "02", 2.0, "", " x "]})
    subset = select_sweep(cfg, where=["n=2", "n=", "n= x "])
    assert subset.grid["n"] == [2, "2", "", " x "]
    assert type(subset.grid["n"][0]) is int


@pytest.mark.parametrize(
    "args, message",
    [
        (["--bench", "one", "--bench", "absent"], "Unknown --bench"),
        (["--where", "size=2"], "Unknown --where axis"),
        (["--where", "n=10", "--where", "n=5"], "Unknown --where value"),
        (["--where", "bad"], "KEY=VALUE"),
        (["--where", "=empty"], "KEY=VALUE"),
    ],
)
def test_invalid_selector_fails_before_output(config: Path, args: list[str], message: str):
    output = config.with_suffix(".json")
    result = runner.invoke(app, ["plan", "--config", str(config), "--output", str(output), *args])
    assert result.exit_code == 1, result.output
    assert message in result.output
    assert not output.exists()


def test_plan_never_launches_builds_or_commands_and_omits_env(config: Path):
    with patch("subprocess.Popen", side_effect=AssertionError("unexpected process")):
        result = runner.invoke(app, ["plan", "--config", str(config), "--preview", "1"])
    assert result.exit_code == 0, result.output
    assert "1 of 12 in configuration order" in result.output
    assert "tool 030" in result.output
    assert "other 30" not in result.output
    assert "No builds or trials were run" in result.output
    assert "API_KEY" not in result.output and "do-not-print" not in result.output
    assert "--private" not in result.output


def test_json_plan_includes_warnings_and_retry_budget_without_reordering(config: Path):
    result = runner.invoke(app, [
        "plan", "--config", str(config), "--json", "--preview", "2",
        "--retries", "2", "--seed", "37", "-j", "3",
    ])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["benchmarks"] == ["one", "two"]
    assert data["axis_sizes"] == {"n": 3, "impl": 2}
    assert data["grid_points"] == 6 and data["benchmark_points"] == 12
    assert data["trials"] == 36 and data["warmups"] == 24
    assert data["builds"] == 1 and data["max_retries"] == 72
    assert data["max_launches"] == 132
    assert data["timeout_budget_sec"] == 198  # All launches, irrespective of workers.
    assert data["limits"]["workers"] == 3 and data["limits"]["shuffle"] is True
    assert data["seed"] == 37 and data["preview_order"] == "configuration"
    assert data["omitted_commands"] == 10
    assert data["preview"] == [
        {"bench": "one", "params": {"n": 30, "impl": v}, "cmd": format_cmd("tool 030 {impl}", {"impl": v})}
        for v in ("two words", "a=b")
    ]
    assert any("prune_on_timeout" in w for w in data["warnings"])
    assert "do-not-print" not in result.stdout and "API_KEY" not in result.stdout
    assert "--private" not in result.stdout


def test_plan_to_file_matches_stdout_for_filtered_grid(config: Path, tmp_path: Path):
    output = tmp_path / "nested" / "plan.json"
    args = [
        "plan", "--config", str(config), "--bench", "two", "--where", "impl=a=b",
        "--where", "n=10", "--where", "n=30",
    ]
    result = runner.invoke(app, [*args, "--output", str(output)])
    assert result.exit_code == 0, result.output
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["builds"] == 0
    assert data["trials"] == 6 and data["warmups"] == 4
    assert [row["cmd"] for row in data["preview"]] == ["other 30 a=b", "other 10 a=b"]
    result = runner.invoke(app, [*args, "--output", "-"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == data


def test_gridless_plan_has_one_point_and_no_timeout(tmp_path: Path):
    cfg = tmp_path / "single.yaml"
    cfg.write_text("benchmarks: [{name: solo, cmd: echo}]", encoding="utf-8")
    result = runner.invoke(app, ["plan", "--config", str(cfg), "--preview", "0", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["grid_points"] == 1
    assert data["preview"] == [] and data["omitted_commands"] == 1
    assert data["timeout_budget_sec"] is None


def test_preview_is_lazy_even_when_the_sweep_is_shuffled():
    cfg = Config([Benchmark("b", "tool {n}")], {"n": [3, 5], "x": [1, 2], "y": [2, 4]})
    with patch("tembench.planning.format_cmd", wraps=format_cmd) as expand:
        plan = plan_sweep(cfg, preview=1)
        assert expand.call_count == 1
    assert plan.preview[0].cmd == "tool 3" and plan.omitted_commands == 7


def test_plan_refuses_to_overwrite_its_input(config: Path):
    original = config.read_bytes()
    result = runner.invoke(app, ["plan", "--config", str(config), "--output", str(config)])
    assert result.exit_code == 1
    assert config.read_bytes() == original


def test_plan_hides_yaml_source_excerpt_with_private_env(tmp_path: Path):
    cfg = tmp_path / "broken.yaml"
    cfg.write_text("benchmarks: [{name: demo, env: {API_KEY: do-not-print, }]", encoding="utf-8")
    result = runner.invoke(app, ["plan", "--config", str(cfg), "--json"])
    assert result.exit_code == 1
    assert "Invalid YAML" in result.output and "do-not-print" not in result.output


def test_run_uses_the_same_filtered_commands_as_plan(tmp_path: Path):
    cfg = tmp_path / "filtered.yaml"
    cfg.write_text(textwrap.dedent("""\
        benchmarks:
          - name: excluded
            cmd: not-installed
          - name: selected
            cmd: "{python} -c pass {n:03d}"
        grid: {n: [9, 5, 1]}
        limits: {shuffle: false, warmups: 0, repeats: 1}
    """), encoding="utf-8")
    args = ["--config", str(cfg), "--bench", "selected", "--where", "n=1", "--where", "n=9"]
    plan = runner.invoke(app, ["plan", *args, "--json"])
    assert plan.exit_code == 0, plan.output
    result = runner.invoke(app, ["run", *args, "--quiet", "--out-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    rows = (tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()
    commands = [{key: row[key] for key in ("bench", "params", "cmd")} for row in map(json.loads, rows)]
    assert len(commands) == 2 and commands == json.loads(plan.stdout)["preview"]


@pytest.mark.parametrize("flag", ["--preview", "--retries", "--workers"])
def test_plan_rejects_negative_counts(config: Path, flag: str):
    result = runner.invoke(app, ["plan", "--config", str(config), flag, "-1"])
    assert result.exit_code == 2, result.output
