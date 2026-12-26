"""Preview the work in a sweep without executing a build or trial."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Optional

import typer
import yaml
from rich.table import Table
from rich.text import Text

from ...config import load_config
from ...planning import SweepPlan, plan_sweep, select_sweep
from ...runner.core import pinning_problem
from ..app import app, console, fail, print_artifact, print_heading


def _show_plan(plan: SweepPlan) -> None:
    limits = plan.limits
    print_heading(
        "Benchmark plan",
        benchmarks=", ".join(plan.benchmarks),
        axes=", ".join(f"{key} ({size})" for key, size in plan.axis_sizes.items()) or "none",
        grid_points=f"{plan.grid_points} per benchmark, {plan.benchmark_points} in total",
        build_steps=plan.builds,
        metric=limits.metric,
        workers=limits.workers,
        run_order=f"shuffled with seed {plan.seed}" if limits.shuffle else "configuration order",
    )
    counts = Table(box=None, show_header=False)
    counts.add_column()
    counts.add_column(justify="right", style="bold")
    counts.add_column(style="dim")
    counts.add_row("Measured trials", str(plan.trials), f"{limits.repeats} per point")
    counts.add_row("Warm-ups", str(plan.warmups), f"{limits.warmups} per point")
    counts.add_row("Maximum retries", str(plan.max_retries), f"{plan.retries_per_trial} per failed trial")
    counts.add_row("Maximum launches", str(plan.max_launches), "excludes builds")
    if plan.timeout_budget_sec is None:
        counts.add_row("Timeout budget", "Unbounded", "no per-launch timeout")
    else:
        counts.add_row("Timeout budget", f"{plan.timeout_budget_sec:g} s", f"{limits.timeout_sec:g} s per launch")
    console.print(counts)
    if plan.timeout_budget_sec is not None:
        console.print("[dim]The budget sums launch timeouts across workers. Builds and overhead are excluded.[/dim]")
    if limits.prune_on_timeout:
        console.print("[dim]Counts assume no points are pruned.[/dim]")
    for warning in plan.warnings:
        console.print(Text(f"! {warning}", style="yellow"))

    if plan.preview:
        console.print()
        console.print(f"[bold]Command preview[/bold]  {len(plan.preview)} of {plan.benchmark_points} in configuration order")
        for item in plan.preview:
            console.print(Text.assemble((item.bench, "dim"), "  ", item.cmd))
    console.print()
    console.print("[green]No builds or trials were run.[/green]")


@app.command()
def plan(
    config: Path = typer.Option(..., exists=True, dir_okay=False, help="Path to YAML config"),
    bench: list[str] = typer.Option(None, "--bench", metavar="NAME", help="Benchmark name, repeat to select several"),
    where: list[str] = typer.Option(None, "--where", metavar="KEY=VALUE", help="Select grid values, repeat to combine filters"),
    preview: int = typer.Option(5, min=0, max=1000, help="Commands to show in configuration order, 0 for counts only"),
    workers: int = typer.Option(0, "--workers", "-j", min=0, help="Parallel workers, 0 keeps the configured count"),
    seed: int = typer.Option(42, help="Record the seed for the run's shuffle"),
    retries: int = typer.Option(0, min=0, help="Retries per failed repetition"),
    as_json: bool = typer.Option(False, "--json", help="Print JSON to stdout"),
    output: Optional[Path] = typer.Option(None, "--output", dir_okay=False, help="Write JSON to this file, or - for stdout"),
) -> None:
    """Count launches and preview expanded commands without running them.

    [bold]Example:[/bold]
        tembench plan --config examples/unique_bench.yaml --where impl=hash_set
    """
    try:
        cfg = select_sweep(load_config(config), bench=bench, where=where)
        if workers:
            cfg.limits.workers = workers
        # Include warnings in the plan itself so stdout remains valid JSON.
        problem = pinning_problem(cfg)
        warnings = [problem] if problem else []
        if cfg.limits.prune_on_timeout and cfg.limits.workers > 1:
            warnings.append("With multiple workers, prune_on_timeout skips only remaining repeats of the timed-out point.")
        result = plan_sweep(cfg, seed=seed, retries=retries, preview=preview, warnings=warnings)
        if not as_json and output is None:
            _show_plan(result)
            return
        data = json.dumps(asdict(result), indent=2, allow_nan=False)
        if output is not None and output != Path("-"):
            if output.exists() and output.samefile(config):
                raise ValueError("The plan output would overwrite the input config.")
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(data + "\n", encoding="utf-8")
            if not as_json:
                print_artifact("Plan JSON", output)
        if as_json or output == Path("-"):
            typer.echo(data)
    except yaml.YAMLError as exc:
        # PyYAML includes a source excerpt that could expose an env value.
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        error = f"Invalid YAML in {config}{location}"
    except (OSError, ValueError, OverflowError) as exc:
        error = f"Cannot plan the sweep: {exc}"
    else:
        return
    if as_json or output == Path("-"):
        typer.echo(error, err=True)
        raise typer.Exit(1)
    raise fail(error)
