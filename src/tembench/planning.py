"""Select a benchmark sweep and estimate the work without running commands."""

from __future__ import annotations

import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import islice, product

from .config import Config, Limits
from .placeholders import format_cmd


def select_sweep(
    cfg: Config, *, bench: Sequence[str] | None = None, where: Sequence[str] | None = None
) -> Config:
    """Keep matching benchmarks and axis values in their original YAML order.

    Compare selectors as text and retain the original values for formatting.
    In particular, selecting `n=3` must still allow the command to use `{n:03d}`.
    Validate every selector, even if a different one for the same axis matches.
    """
    names = {b.name for b in cfg.benchmarks}
    for name in bench or ():
        if name not in names:
            raise ValueError(f"Unknown --bench {name!r}. Available benchmarks: {', '.join(sorted(names))}")
    selected = set(bench or ())
    benchmarks = [b for b in cfg.benchmarks if not selected or b.name in selected]

    allowed: dict[str, set[str]] = {}
    for selector in where or ():
        key, sep, value = selector.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"Expected --where KEY=VALUE, got {selector!r}")
        if key not in cfg.grid:
            axes = ", ".join(cfg.grid) or "(none)"
            raise ValueError(f"Unknown --where axis {key!r}. Available axes: {axes}")
        allowed.setdefault(key, set()).add(value)

    grid = {}
    for key, values in cfg.grid.items():
        if key in allowed:
            missing = allowed[key].difference(map(str, values))
            if missing:
                options = ", ".join(repr(str(v)) for v in values[:8])
                more = ", …" if len(values) > 8 else ""
                raise ValueError(f"Unknown --where value {min(missing)!r} for {key!r}. Available values: {options}{more}")
            grid[key] = [v for v in values if str(v) in allowed[key]]
        else:
            grid[key] = values.copy()
    if not benchmarks or any(not values for values in grid.values()):
        raise ValueError("The selection would produce an empty sweep.")
    return replace(cfg, benchmarks=benchmarks, grid=grid, limits=replace(cfg.limits))


@dataclass(frozen=True)
class PlannedCommand:
    bench: str
    params: dict[str, object]
    cmd: str


@dataclass(frozen=True)
class SweepPlan:
    """Serializable plan. Never include a Benchmark, its build script or its env."""

    benchmarks: list[str]
    axis_sizes: dict[str, int]
    limits: Limits
    pin_cpu: int | None
    seed: int
    retries_per_trial: int
    builds: int
    grid_points: int
    benchmark_points: int
    trials: int
    warmups: int
    max_retries: int
    max_launches: int
    timeout_budget_sec: float | None
    preview: list[PlannedCommand]
    omitted_commands: int
    warnings: list[str]
    preview_order: str = "configuration"


def _commands(cfg: Config) -> Iterator[PlannedCommand]:
    # Preview configuration order even when the runner shuffles. This avoids
    # allocating all points just to show a few and keeps plan diffs stable.
    for bench in cfg.benchmarks:
        for values in product(*cfg.grid.values()):
            params = dict(zip(cfg.grid, values))
            yield PlannedCommand(bench.name, params, format_cmd(bench.cmd, params))


def plan_sweep(
    cfg: Config, *, seed: int = 42, retries: int = 0, preview: int = 5, warnings: Sequence[str] = ()
) -> SweepPlan:
    """Count all planned repetitions, assuming no pruning or build failures."""
    if retries < 0 or preview < 0:
        raise ValueError("Retries and preview size must be non-negative.")
    limits = cfg.limits
    grid_points = math.prod(len(values) for values in cfg.grid.values())
    pairs = len(cfg.benchmarks) * grid_points
    trials = pairs * limits.repeats
    warmups = pairs * limits.warmups
    max_retries = trials * retries  # The runner never retries a warm-up.
    max_launches = trials + warmups + max_retries
    timeout_budget = None if limits.timeout_sec is None else limits.timeout_sec * max_launches
    if isinstance(timeout_budget, float) and not math.isfinite(timeout_budget):
        raise ValueError("The total timeout budget exceeds the numeric range.")
    commands = list(islice(_commands(cfg), preview))
    return SweepPlan(
        benchmarks=[b.name for b in cfg.benchmarks],
        axis_sizes={key: len(values) for key, values in cfg.grid.items()},
        limits=replace(limits),
        pin_cpu=cfg.pin_cpu,
        seed=seed,
        retries_per_trial=retries,
        builds=sum(bool(b.build) for b in cfg.benchmarks),
        grid_points=grid_points,
        benchmark_points=pairs,
        trials=trials,
        warmups=warmups,
        max_retries=max_retries,
        max_launches=max_launches,
        timeout_budget_sec=timeout_budget,
        preview=commands,
        omitted_commands=pairs - len(commands),
        warnings=list(warnings),
    )
