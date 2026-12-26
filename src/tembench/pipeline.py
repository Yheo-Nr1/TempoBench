"""Orchestrate one selected sweep and publish a self-contained results directory."""

from __future__ import annotations

import math
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import Config
from .manifest import ARTIFACTS, COMPARISON_FILES, MANIFEST, PipelineResult, describe_file
from .planning import plan_sweep
from .plotting import fit_runtime
from .reporting import generate_report
from .reporting.comparison import _measurement
from .reporting.exports import write_comparison_outputs
from .runner import TrialResult, run_benchmarks
from .runner.provenance import PROVENANCE_FILENAME
from .summarize import (
    TIME_SOURCE_COL,
    ReadDiagnostics,
    infer_series_column,
    infer_x_column,
    preferred_time_column,
    read_summary_csv,
    summarize_runs,
)


def _preflight(out_dir: Path, resume: bool, config_path: Path | None, baseline: Path | None) -> None:
    inputs = [p for p in (config_path, baseline) if p is not None]
    for name in sorted(ARTIFACTS | {MANIFEST}):
        path = out_dir / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Expected a regular output file at {path}.")
        if not path.exists():
            continue
        if any(path.samefile(source) for source in inputs):
            raise ValueError(f"Pipeline output would overwrite an input file: {path}")
        if not resume or not (out_dir / "runs.jsonl").is_file():
            raise ValueError(f"{path} already exists. Choose a new --out-dir or use --resume with a matching run.")
        if name in COMPARISON_FILES and baseline is None:
            raise ValueError(f"{path} would become stale. Supply --baseline to regenerate comparisons.")
    if baseline is not None:
        df = read_summary_csv(baseline)
        y = preferred_time_column(df.columns)
        if df.empty or y is None or _measurement(df[y]).dropna().empty:
            raise ValueError(f"No usable baseline timings in {baseline}.")


def _report(
    out_dir: Path, stage: Path, result: PipelineResult, *, strategy: str, offline: bool
) -> None:
    runs = out_dir / "runs.jsonl"
    diagnostics = ReadDiagnostics()
    df = summarize_runs(runs, diagnostics=diagnostics)
    y = preferred_time_column(df.columns)
    if diagnostics.skipped:
        raise ValueError(diagnostics.message())
    if df.empty or y is None or not df[y].notna().any():
        result.failures.append("No usable trial timings. Inspect runs.jsonl for diagnostics.")
        return

    result.configurations = len(df)
    result.time_sources = dict(Counter(df[TIME_SOURCE_COL].dropna()))
    summary = stage / "summary.csv"
    df.to_csv(summary, index=False)
    # Match the CSV types used by the report, including quoted numeric
    # axis labels that pandas infers as numbers on the round trip.
    df = read_summary_csv(summary)
    x = infer_x_column(df)
    series = infer_series_column(df, x) if x else None
    fits = None
    if x:
        fits, _ = fit_runtime(df, x=x, y=y, color=series, complexity_strategy=strategy)
        if not fits.empty:
            fits.to_csv(stage / "fits.csv", index=False)
            result.fit_confidence = dict(Counter(fits["confidence"]))
    generate_report(
        summary_csv=summary, runs_jsonl=runs, fits_csv=fits, output_path=stage / "report.html",
        provenance_json=out_dir / PROVENANCE_FILENAME, x=x, series=series,
        complexity_strategy=strategy, offline=offline,
    )


def run_pipeline(
    cfg: Config,
    out_dir: Path,
    *,
    config_path: Path | None = None,
    baseline: Path | None = None,
    threshold_pct: float = 5.0,
    seed: int = 42,
    retries: int = 0,
    resume: bool = False,
    strict: bool = False,
    strategy: str = "heuristic",
    offline: bool = False,
) -> PipelineResult:
    """Run a sweep and keep all available evidence, including on a failed gate."""
    if not math.isfinite(threshold_pct) or threshold_pct < 0:
        raise ValueError("The regression threshold must be finite and non-negative.")
    _preflight(out_dir, resume, config_path, baseline)
    plan = plan_sweep(cfg, seed=seed, retries=retries, preview=0)
    result = PipelineResult(plan.trials, seed, cfg.limits.workers, retries, strict)
    if baseline is not None:
        result.threshold_pct = threshold_pct
        result.baseline_sha256 = str(describe_file(baseline)["sha256"])
    counts: Counter[str] = Counter()

    def recorded(bench: str, params: dict[str, object], rep: int, repeats: int, trial: TrialResult) -> None:
        counts[trial.status] += 1

    def reused(trial: TrialResult) -> None:
        result.reused_trials += 1
        counts[trial.status] += 1

    run_benchmarks(
        cfg, out_dir / "runs.jsonl", seed=seed, retries=retries, resume=resume,
        on_trial=recorded, on_reuse=reused,
    )
    result.statuses = dict(sorted(counts.items()))
    if sum(counts.values()) != plan.trials:
        result.failures.append(f"Expected {plan.trials} trial records, got {sum(counts.values())}.")
    if counts["failed"] or counts["error"]:
        result.failures.append(f'{counts["failed"]} failed and {counts["error"]} errored trial(s).')
    if strict and (counts["timeout"] or counts["skipped"]):
        result.failures.append(f'{counts["timeout"]} timed out and {counts["skipped"]} skipped trial(s).')

    # Keep raw checkpoints visible during execution. Publish derived files
    # only after rendering and serialization have completed.
    with TemporaryDirectory(dir=out_dir) as temporary:
        stage = Path(temporary)
        _report(out_dir, stage, result, strategy=strategy, offline=offline)
        if baseline is not None and result.configurations:
            if describe_file(baseline)["sha256"] != result.baseline_sha256:
                raise ValueError("Baseline changed during the run. Check the input and retry with --resume.")
            try:
                _, result.comparison = write_comparison_outputs(
                    stage / "summary.csv", baseline, threshold_pct=threshold_pct,
                    output=stage / "comparison.html", output_csv=stage / "comparison.csv",
                    output_json=stage / "comparison.json", output_markdown=stage / "comparison.md",
                    output_junit=stage / "comparison.xml", offline=offline,
                    current_name=str(out_dir / "summary.csv"), baseline_name=str(baseline),
                )
            except ValueError as exc:
                result.failures.append(f"Comparison failed: {exc}")
            else:
                if regressions := result.comparison["regressions"]:
                    result.failures.append(f"{regressions} regression(s) against the baseline.")
        result.publish(stage, out_dir)
    return result
