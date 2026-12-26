"""Validate a checkpoint before launching commands or modifying its artifacts."""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..config import Config, Limits
from ..placeholders import builtin_placeholders, format_cmd
from .provenance import PROVENANCE_FILENAME, read_provenance
from .result import TrialResult
from .serial import _series_key, _should_prune_key

ReuseCallback = Callable[[TrialResult], None]


def config_fingerprint(cfg: Config, seed: int, retries: int) -> str:
    """Identify the effective sweep without writing environment values to disk."""
    settings = {
        "config": asdict(cfg),
        # JSON sorting would erase the order in which the axes are expanded.
        "axes": list(cfg.grid),
        "seed": seed,
        "retries": retries,
        "cwd": str(Path.cwd()),
        "python": builtin_placeholders()["python"],
    }
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Point:
    index: int
    params: dict[str, object]
    remaining: int
    timed_out: bool


@dataclass
class Sweep:
    """Retain one counter per recorded point, never the captured output."""

    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    counts: Counter[tuple[str, int]] = field(default_factory=Counter)
    timeouts: set[tuple[str, int]] = field(default_factory=set)
    provenance: dict | None = None

    def points(self, bench: str, grid: list[dict[str, object]], repeats: int) -> Iterator[Point]:
        # A position in the seeded grid distinguishes duplicate axis values.
        # Completed points still participate in serial timeout pruning.
        for index, params in enumerate(grid):
            key = bench, index
            yield Point(index, params, repeats - self.counts[key], key in self.timeouts)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _check_result(row: dict, limits: Limits, retries: int) -> None:
    status = row.get("status")
    if status not in ("ok", "failed", "error", "skipped", "timeout"):
        raise ValueError("invalid trial status")
    if not isinstance(row.get("ts"), str) or not row["ts"]:
        raise ValueError("missing timestamp")
    if row.get("metric") != limits.metric:
        raise ValueError("timing metric does not match the config")
    if status == "skipped":
        if not limits.prune_on_timeout or limits.timeout_sec is None:
            raise ValueError("skipped trial without timeout pruning")
        if any(field in row for field in ("rc", "wall_ms", "reported_ms", "peak_rss_mb", "stdout", "stderr", "attempts")):
            raise ValueError("skipped trial contains a measurement")
    if status == "timeout" and limits.timeout_sec is None:
        raise ValueError("timeout without a time limit")
    for field_name in ("stdout", "stderr"):
        if field_name in row and not isinstance(row[field_name], str):
            raise ValueError(f"invalid {field_name}")
    attempts = row.get("attempts", 1)
    if type(attempts) is not int or not 1 <= attempts <= retries + 1:
        raise ValueError("invalid attempt count")
    for field_name in ("wall_ms", "reported_ms", "peak_rss_mb"):
        if field_name in row:
            value = row[field_name]
            if type(value) not in (int, float) or not 0 <= value < math.inf:
                raise ValueError(f"invalid {field_name}")
    if row.get("rc") is not None and type(row["rc"]) is not int:
        raise ValueError("invalid exit code")
    if status in ("ok", "failed", "timeout") and "wall_ms" not in row:
        raise ValueError("missing trial duration")
    if status == "ok" and (row.get("rc") != 0 or (limits.metric == "reported" and "reported_ms" not in row)):
        raise ValueError("successful trial has no valid measurement")


def load_sweep(
    cfg: Config,
    path: Path,
    grid: list[dict[str, object]],
    fingerprint: str,
    retries: int,
    on_reuse: ReuseCallback | None,
) -> Sweep:
    """Check all records before writing. A torn last line also requires repair."""
    snapshot = path.parent / PROVENANCE_FILENAME
    if not path.exists() and not snapshot.exists():
        return Sweep()
    prov = read_provenance(snapshot)
    if not path.is_file() or not prov or not isinstance(prov.get("run_id"), str) or not prov["run_id"]:
        raise ValueError(f"Cannot resume without the original {path.name} and matching {snapshot.name}.")
    if prov.get("appended") or "previous" in prov:
        raise ValueError("Cannot resume a log combining appended sweeps.")
    if prov.get("config_sha256") != fingerprint:
        raise ValueError("Cannot resume: config, seed, retries, workers, directory or interpreter changed.")
    if not isinstance(prov.get("resumes", []), list):
        raise ValueError(f"Cannot resume: malformed {snapshot.name}.")

    sweep = Sweep(run_id=prov["run_id"], provenance=prov)
    benchmarks = {bench.name: bench for bench in cfg.benchmarks}
    timed_out_sizes: dict[tuple, set[object]] = {}
    growth = cfg.limits.growth_key
    with path.open("rb") as handle:
        for number, line in enumerate(handle, 1):
            try:
                row = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_keys)
                if not isinstance(row, dict) or row.get("run_id") != sweep.run_id:
                    raise ValueError("record does not belong to this sweep")
                name, index, rep = row.get("bench"), row.get("point_index"), row.get("rep")
                if not isinstance(name, str) or name not in benchmarks or type(index) is not int or not 0 <= index < len(grid):
                    raise ValueError("unknown benchmark or grid point")
                key = name, index
                if type(rep) is not int or rep != sweep.counts[key] + 1 or rep > cfg.limits.repeats:
                    raise ValueError("duplicate, missing or out-of-order repetition")
                params = grid[index]
                # Unlike Python equality, JSON distinguishes 1, 1.0 and true.
                if json.dumps(row.get("params"), sort_keys=True) != json.dumps(params, sort_keys=True):
                    raise ValueError("parameters do not match the grid")
                if row.get("cmd") != format_cmd(benchmarks[name].cmd, params):
                    raise ValueError("command does not match the config")
                _check_result(row, cfg.limits, retries)
                if row["status"] in ("timeout", "skipped"):
                    # Parallel pruning ends at the current point. Only a
                    # serial timeout can explain a skip at a larger size.
                    pruned = key in sweep.timeouts
                    if cfg.limits.workers == 1 and growth and growth in params:
                        series = name, _series_key(params, growth)
                        sizes = timed_out_sizes.setdefault(series, set())
                        if row["status"] == "timeout":
                            sizes.add(params[growth])
                        else:
                            pruned = pruned or _should_prune_key(sizes, params[growth])
                    if row["status"] == "skipped" and not pruned:
                        raise ValueError("skipped trial has no preceding timeout in this series")
                if cfg.limits.prune_on_timeout and key in sweep.timeouts and row["status"] != "skipped":
                    raise ValueError("unexpected repetition after a pruned timeout")
            except (ValueError, RecursionError) as exc:
                raise ValueError(f"Cannot resume {path.name} at line {number}: {exc}") from None

            sweep.counts[key] += 1
            if row["status"] == "timeout":
                sweep.timeouts.add(key)
            if on_reuse:
                on_reuse(TrialResult.from_dict(row))
    return sweep
