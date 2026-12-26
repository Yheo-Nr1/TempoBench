"""One-command sweeps and verification of published result directories."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

from ...manifest import MANIFEST, verify_manifest
from ...pipeline import run_pipeline
from ...planning import select_sweep
from ..app import (
    OFFLINE_OPTION,
    STRATEGY_OPTION,
    ComplexityStrategy,
    app,
    console,
    fail,
    load_config_or_fail,
    print_artifact,
    print_heading,
)


@app.command()
def pipeline(
    config: Path = typer.Option(..., exists=True, dir_okay=False, help="Path to YAML config"),
    out_dir: Path = typer.Option(Path("artifacts"), file_okay=False, help="Directory for this sweep"),
    bench: list[str] = typer.Option(None, "--bench", help="Benchmark name, repeat to select several"),
    where: list[str] = typer.Option(None, "--where", metavar="KEY=VALUE", help="Select grid values, repeat to combine filters"),
    seed: int = typer.Option(42, help="Random seed for sweep order"),
    retries: int = typer.Option(0, min=0, help="Retries per failed repetition"),
    workers: int = typer.Option(0, "--workers", "-j", min=0, help="Parallel workers, 0 keeps the configured count"),
    resume: bool = typer.Option(False, "--resume", help="Continue a matching run and regenerate derived files"),
    strict: bool = typer.Option(False, "--strict", help="Also fail on skipped or timed-out trials"),
    baseline: Optional[Path] = typer.Option(None, exists=True, dir_okay=False, help="Compare against this previous summary CSV"),
    threshold: Optional[float] = typer.Option(None, help="Allowed slowdown in percent with --baseline (default 5)"),
    complexity_strategy: ComplexityStrategy = STRATEGY_OPTION,
    offline: bool = OFFLINE_OPTION,
) -> None:
    """Run, summarize, fit, report and optionally compare a benchmark sweep.

    [bold]Example:[/bold]
        tembench pipeline --config examples/quickstart.yaml --out-dir results
    """
    if threshold is not None and baseline is None:
        raise fail("--threshold requires --baseline.")
    try:
        cfg = select_sweep(load_config_or_fail(config, workers=workers or None), bench=bench, where=where)
        print_heading("Benchmark pipeline", config=config, output=out_dir, workers=cfg.limits.workers)
        result = run_pipeline(
            cfg, out_dir, config_path=config, baseline=baseline, threshold_pct=5.0 if threshold is None else threshold,
            seed=seed, retries=retries, resume=resume, strict=strict, strategy=complexity_strategy.value, offline=offline,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        raise fail(f"Pipeline stopped: {exc}") from None

    counts = ", ".join(f"{n} {status}" for status, n in result.statuses.items())
    console.print(f"Trials  {counts} ({result.reused_trials} reused)")
    if result.comparison is not None:
        console.print(f"Baseline  {result.comparison['compared']} compared, {result.comparison['regressions']} regression(s)")
    for name in ("report.html", "comparison.html"):
        if name in result.artifacts:
            print_artifact(name, out_dir / name)
    if result.archived_directory:
        console.print(f"Moved superseded files to {result.archived_directory}/", markup=False)
    print_artifact("Manifest", out_dir / MANIFEST)
    if not result.passed:
        raise fail(" ".join(result.failures), f"Inspect the trials with tembench inspect --runs {out_dir / 'runs.jsonl'}")


@app.command()
def verify(
    manifest: Path = typer.Option(Path("artifacts") / MANIFEST, exists=True, dir_okay=False, help="Pipeline manifest to check"),
    require_passed: bool = typer.Option(False, "--require-passed", help="Also fail if the recorded pipeline failed"),
) -> None:
    """Verify the sizes and SHA-256 digests of files in a pipeline manifest."""
    try:
        data = verify_manifest(manifest)
    except (OSError, ValueError, RecursionError) as exc:
        raise fail(f"Verification failed: {exc}") from None
    outcome = "passed" if data["passed"] else "failed"
    console.print(f"Verified {len(data['artifacts'])} files. Recorded pipeline outcome: {outcome}.")
    if require_passed and not data["passed"]:
        raise fail("The recorded pipeline failed.")
