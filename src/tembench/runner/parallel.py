"""Parallel benchmark execution via ProcessPoolExecutor."""

from __future__ import annotations

import multiprocessing
import sys
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool

import __main__

from ..config import Config
from .grid import _run_grid_point, error_records, skipped_record
from .process import build_once
from .result import ResultWriter, TrialResult
from .resume import Point


def _run_parallel(
    cfg: Config,
    writer: ResultWriter,
    points: list[dict[str, object]],
    retries: int,
    workers: int,
) -> None:
    """Run grid points concurrently.

    Results are written from this process only, as each point completes.
    Points are dispatched independently, so a timeout cannot prune the larger
    inputs of its series; it only ends that point's own repetitions.
    """
    limits = cfg.limits
    # Forking the CLI can inherit locks held by progress or native library
    # threads. Spawn fresh Linux workers when the main module is importable.
    # Preserve the platform bootstrap for interactive and frozen applications.
    main_file = getattr(__main__, "__file__", None)
    context = None
    if (
        sys.platform == "linux"
        and main_file
        and not main_file.startswith("<")
        and not getattr(sys, "frozen", False)
        and "__compiled__" not in globals()
    ):
        context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=workers, mp_context=context) as pool:
        for bench in cfg.benchmarks:
            built = False
            build_error = None

            # Each Future owns its results, including the output tails of
            # every repetition. Bound both queued work and retained results
            # to two grid points per worker, even for a very large sweep.
            pending: dict[Future[list[TrialResult]], Point] = {}

            def emit_completed() -> None:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    point = pending.pop(future)
                    try:
                        results = future.result()
                    except Exception as exc:
                        results = error_records(bench, point.params, point.remaining, str(exc), limits.metric)
                    writer.emit(bench.name, point, results)

            for point in writer.points(bench.name, points):
                if not point.remaining:
                    continue
                params = point.params
                if limits.prune_on_timeout and point.timed_out:
                    writer.emit(bench.name, point, (skipped_record(bench, params, limits.metric) for _ in range(point.remaining)))
                    continue
                if not built:
                    build_error = build_once(bench)
                    built = True
                if build_error:
                    writer.emit(bench.name, point, error_records(bench, params, point.remaining, build_error, limits.metric))
                    continue
                if len(pending) >= 2 * workers:
                    emit_completed()
                try:
                    future = pool.submit(
                        _run_grid_point,
                        bench,
                        params,
                        limits.timeout_sec,
                        limits.warmups,
                        point.remaining,
                        retries,
                        limits.rss_poll_interval_sec,
                        limits.metric,
                        limits.prune_on_timeout,
                    )
                except BrokenProcessPool as exc:
                    writer.emit(bench.name, point, error_records(bench, params, point.remaining, str(exc), limits.metric))
                else:
                    pending[future] = point
            while pending:
                emit_completed()
