"""`tembench run` — execute configured benchmarks and write JSONL results."""

from __future__ import annotations

import math
import time
from collections import Counter
from pathlib import Path

import typer
from rich.markup import escape
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
)
from rich.table import Table
from rich.text import Text

from ...planning import select_sweep
from ...runner import TrialResult, run_benchmarks
from ..app import app, console, fail, load_config_or_fail, print_artifact, print_heading

#: Statuses that always indicate a broken setup or a crashing command.
_BROKEN_STATUSES = ("error", "failed")
#: Statuses that a sweep may produce on purpose, e.g. when probing for the
#: input size at which an implementation stops being viable.
_TOLERATED_STATUSES = ("timeout", "skipped")


def _failure_reason(record: TrialResult) -> str:
    """Summarize why a trial did not succeed, preferring the command's own words."""
    for stream in (record.stderr, record.stdout):
        text = (stream or "").strip()
        if text:
            return text.splitlines()[-1].strip()[:160]
    rc = record.rc
    return f"exit code {rc}" if rc is not None else "no output captured"


@app.command()
def run(
    config: Path = typer.Option(
        ..., exists=True, dir_okay=False, help="Path to YAML config"
    ),
    out_dir: Path = typer.Option(Path("artifacts"), help="Directory for artifacts"),
    seed: int = typer.Option(42, help="Random seed for sweep order"),
    retries: int = typer.Option(0, help="Retries per failed repetition"),
    append: bool = typer.Option(
        False, help="Append to existing runs.jsonl instead of overwriting it"
    ),
    resume: bool = typer.Option(
        False, "--resume", help="Continue an interrupted sweep, keeping every recorded repetition"
    ),
    bench: list[str] = typer.Option(None, "--bench", help="Run a named benchmark (repeat for more names)"),
    where: list[str] = typer.Option(None, "--where", help="Select grid values with AXIS=VALUE (repeatable)"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress progress output"),
    workers: int = typer.Option(
        0, "--workers", "-j", help="Parallel workers (0 = use config value, default 1)"
    ),
    allow_failures: bool = typer.Option(
        False,
        "--allow-failures",
        help="Exit 0 even when trials fail (default: a failed or errored trial exits 1)",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Also exit non-zero on timed-out or skipped trials",
    ),
):
    """Execute configured benchmarks and write JSONL results.

    [bold]Example:[/bold]
        tembench run --config examples/unique_bench.yaml --out-dir artifacts
    """
    if workers < 0:
        raise fail("--workers must not be negative.")
    if retries < 0:
        raise fail("--retries must not be negative.")
    if append and resume:
        raise fail("--append and --resume are mutually exclusive.")
    # --workers overrides the config; 0 keeps the config's value.
    cfg = load_config_or_fail(config, workers=workers or None)
    try:
        cfg = select_sweep(cfg, bench=bench, where=where)
    except ValueError as exc:
        raise fail(str(exc)) from None
    results_path = out_dir / "runs.jsonl"

    points = math.prod(len(values) for values in cfg.grid.values())
    total_trials = len(cfg.benchmarks) * points * cfg.limits.repeats
    started = time.perf_counter()
    if not quiet:
        print_heading(
            "Running Benchmarks",
            config=config,
            output=out_dir,
            plan=f"{len(cfg.benchmarks)} benchmark(s) x {points} grid point(s) x {cfg.limits.repeats} repeat(s)",
            workers=cfg.limits.workers,
        )
        if cfg.limits.workers > 1:
            console.print(
                f"[dim]Workers:[/dim] {cfg.limits.workers}  [yellow]⚠ parallel mode — timings may have cross-talk[/yellow]"
            )
        console.print()

    # Resume counts the entire sweep. An independent --append invocation
    # still determines its exit status from new records alone.
    statuses: Counter[str] = Counter()
    reasons: Counter[tuple[str, str]] = Counter()
    measured_ms = 0.0
    retried = 0
    reused = 0
    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
        disable=quiet,
    )
    task_id = progress.add_task("Running benchmarks", total=total_trials)

    def count_trial(result: TrialResult) -> None:
        nonlocal measured_ms, retried
        statuses[result.status] += 1
        if quiet:
            return
        if result.status in _BROKEN_STATUSES:
            reasons[result.status, _failure_reason(result)] += 1
        measured_ms += result.wall_ms or 0.0
        if result.status == "ok" and result.attempts > 1:
            retried += 1

    def on_reuse(result: TrialResult) -> None:
        nonlocal reused
        reused += 1
        count_trial(result)
        if not quiet:
            progress.update(task_id, advance=1, description="Checking saved trials")

    def on_trial(bench_name, params, rep, total_reps, result: TrialResult) -> None:
        count_trial(result)
        if quiet:
            return
        label = f"[dim]{escape(bench_name)}[/dim] {escape(str(params))}"
        progress.update(task_id, advance=1, description=label)

    try:
        with progress:
            run_benchmarks(
                cfg, results_path, seed=seed, retries=retries, on_trial=on_trial,
                append=append, resume=resume, on_reuse=on_reuse,
            )
    except (OSError, ValueError) as exc:
        raise fail(str(exc)) from None

    elapsed = time.perf_counter() - started
    broken = sum(statuses.get(s, 0) for s in _BROKEN_STATUSES)
    tolerated = sum(statuses.get(s, 0) for s in _TOLERATED_STATUSES)

    if not quiet:
        console.print()
        if resume:
            console.print(f"Reused {reused} saved trial(s). Recorded {total_trials - reused} new trial(s).")
        summary = Table(title="Run complete", box=None)
        summary.add_column("Successful", justify="right", style="green bold")
        summary.add_column("Failed", justify="right", style="red bold")
        summary.add_column("Errors", justify="right", style="red bold")
        summary.add_column("Timed out", justify="right", style="yellow bold")
        summary.add_column("Skipped", justify="right", style="yellow")
        summary.add_column("Elapsed", justify="right")
        summary.add_row(
            str(statuses.get("ok", 0)),
            str(statuses.get("failed", 0)),
            str(statuses.get("error", 0)),
            str(statuses.get("timeout", 0)),
            str(statuses.get("skipped", 0)),
            f"{elapsed:.2f} s",
        )
        console.print(summary)
        if measured_ms:
            console.print(f"[dim]Total measured command time: {measured_ms / 1000:.2f} s[/dim]")
        if retried:
            # Counted as successful, but a benchmark that needs retries to pass
            # is flaky, and that should not go unnoticed.
            console.print(f"[yellow]![/yellow] {retried} successful trial(s) needed a retry.")

        if reasons:
            console.print()
            why = Table(title="Why trials did not succeed", box=None, title_style="red bold")
            why.add_column("Status", style="red")
            why.add_column("Count", justify="right")
            why.add_column("Last message from the command", overflow="fold")
            for (status, reason), count in sorted(
                reasons.items(), key=lambda item: -item[1]
            ):
                why.add_row(status, str(count), Text(reason))
            console.print(why)

        console.print()
        print_artifact("Raw benchmark data", results_path)

    if statuses.get("ok", 0) == 0:
        raise fail(
            "No trial succeeded — there is nothing to summarize.",
            f"Inspect the captured output: tembench inspect --runs {results_path}",
        )
    if broken and not allow_failures:
        raise fail(
            f"{broken} trial(s) failed or errored.",
            "Re-run with --allow-failures to keep the partial results and exit 0.",
        )
    if tolerated and strict and not allow_failures:
        raise fail(f"{tolerated} trial(s) timed out or were skipped (--strict).")

    if not quiet:
        console.print()
        console.print("[bold]Next step[/bold]")
        console.print(f"  tembench summarize --runs {results_path} --out-csv {out_dir / 'summary.csv'}")
