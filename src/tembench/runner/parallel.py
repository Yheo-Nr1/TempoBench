"""Parallel benchmark execution via ProcessPoolExecutor."""

from __future__ import annotations

import multiprocessing
import sys
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool

import __main__

from ..config import Config
from .grid import _run_grid_point, error_records
from .process import build_once
from .result import ResultWriter, TrialResult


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
            build_error = build_once(bench)
            if build_error:
                for params in points:
                    writer.emit(bench.name, params, error_records(bench, params, limits.repeats, build_error, limits.metric))
                continue

            # Each Future owns its results, including the output tails of
            # every repetition. Bound both queued work and retained results
            # to two grid points per worker, even for a very large sweep.
            pending: dict[Future[list[TrialResult]], dict[str, object]] = {}

            def emit_completed() -> None:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    point = pending.pop(future)
                    try:
                        results = future.result()
                    except Exception as exc:
                        results = error_records(bench, point, limits.repeats, str(exc), limits.metric)
                    writer.emit(bench.name, point, results)

            for params in points:
                if len(pending) >= 2 * workers:
                    emit_completed()
                try:
                    future = pool.submit(
                        _run_grid_point,
                        bench,
                        params,
                        limits.timeout_sec,
                        limits.warmups,
                        limits.repeats,
                        retries,
                        limits.rss_poll_interval_sec,
                        limits.metric,
                        limits.prune_on_timeout,
                    )
                except BrokenProcessPool as exc:
                    writer.emit(bench.name, params, error_records(bench, params, limits.repeats, str(exc), limits.metric))
                else:
                    pending[future] = params
            while pending:
                emit_completed()
