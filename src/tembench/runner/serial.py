"""Sequential benchmark execution path (preserves prune-on-timeout semantics)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from ..config import Config
from .grid import _iter_grid_point, error_records, skipped_record
from .process import build_once
from .result import ResultWriter


def _should_prune_key(timed_out_keys: set[object], key_val: object) -> bool:
    """Return True when a key should be skipped after a smaller/equal timeout."""
    for timed_out_key in timed_out_keys:
        try:
            if cast(Any, key_val) >= cast(Any, timed_out_key):
                return True
        except TypeError:
            if key_val == timed_out_key:
                return True
    return False


def _series_key(params: Mapping[str, object], growth_key: str) -> tuple:
    """Identify the sweep a grid point belongs to, ignoring the input size.

    Timing out says something about one implementation at one size, not about
    every implementation at that size.  Pruning is therefore scoped to the other
    grid axes, so a slow quadratic implementation cannot truncate the sweep of a
    fast one and starve its complexity fit of data points.
    """
    return tuple(sorted((k, repr(v)) for k, v in params.items() if k != growth_key))


def _run_serial(
    cfg: Config,
    writer: ResultWriter,
    points: list[dict[str, object]],
    retries: int,
    cpu: int | None,
) -> None:
    """Run every grid point in turn, pruning larger inputs after a timeout."""
    limits = cfg.limits
    gk = limits.growth_key
    for bench in cfg.benchmarks:
        built = False
        build_error = None
        timed_out_by_series: dict[tuple, set] = {}
        for point in writer.points(bench.name, points):
            params = point.params
            key_val = params.get(gk) if gk else None
            prune = limits.prune_on_timeout and gk is not None and key_val is not None
            series = _series_key(params, gk) if prune and gk else ()
            if prune and point.timed_out:
                timed_out_by_series.setdefault(series, set()).add(key_val)
            if not point.remaining:
                continue
            if (limits.prune_on_timeout and point.timed_out) or (
                prune and _should_prune_key(timed_out_by_series.get(series, set()), key_val)
            ):
                writer.emit(
                    bench.name,
                    point,
                    (skipped_record(bench, params, limits.metric) for _ in range(point.remaining)),
                )
                continue

            if not built:
                build_error = build_once(bench)
                built = True
            if build_error:
                writer.emit(bench.name, point, error_records(bench, params, point.remaining, build_error, limits.metric))
                continue
            results = _iter_grid_point(
                bench,
                params,
                limits.timeout_sec,
                limits.warmups,
                point.remaining,
                retries,
                limits.rss_poll_interval_sec,
                limits.metric,
                prune_on_timeout=limits.prune_on_timeout,
                cpu=cpu,
            )
            timed_out = writer.emit(bench.name, point, results)
            if prune and timed_out:
                timed_out_by_series.setdefault(series, set()).add(key_val)
