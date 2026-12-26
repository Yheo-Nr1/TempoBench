from __future__ import annotations

import math
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from yaml.nodes import MappingNode

from .command import split_command
from .placeholders import BUILTIN_PLACEHOLDER_NAMES, format_cmd, template_fields

#: How the per-trial duration used for summaries and complexity fitting is chosen.
#:
#: ``wall``      always use the wall-clock time of the whole process;
#: ``reported``  require the command to print a ``TEMPOBENCH_MS`` marker, and
#:               fail the trial when it does not;
#: ``auto``      use the marker when present, otherwise fall back to wall time.
METRICS = ("auto", "wall", "reported")


@dataclass
class Benchmark:
    name: str
    cmd: str
    build: Optional[str] = None
    workdir: Optional[str] = None
    env: Dict[str, str] = field(default_factory=dict)


@dataclass
class Limits:
    timeout_sec: Optional[float] = None
    warmups: int = 1
    repeats: int = 3
    rss_poll_interval_sec: float = 0.01
    prune_on_timeout: bool = False
    shuffle: bool = True
    growth_key: Optional[str] = "n"
    workers: int = 1
    metric: str = "auto"


@dataclass
class Config:
    benchmarks: List[Benchmark]
    grid: Dict[str, List[Any]]
    limits: Limits = field(default_factory=Limits)
    pin_cpu: Optional[int] = None


class _ConfigLoader(yaml.SafeLoader):
    """Check explicit YAML keys before merges and dict construction lose them."""

    def compose_mapping_node(self, anchor: Any) -> MappingNode:
        node = super().compose_mapping_node(anchor)
        seen: set[str] = set()
        for key, _ in node.value:
            if key.tag == "tag:yaml.org,2002:merge":
                continue  # An explicit key may override a merged default.
            if key.tag != "tag:yaml.org,2002:str":
                raise ValueError(f"line {key.start_mark.line + 1}: mapping keys must be strings; quote {key.value!r}")
            if key.value in seen:
                raise ValueError(f"line {key.start_mark.line + 1}: duplicate YAML key {key.value!r}")
            seen.add(key.value)
        return node


def _validate_cmd_templates(benches: List[Benchmark], grid: Dict[str, List[Any]]) -> None:
    """Ensure every benchmark command expands at every grid point.

    A format spec that does not suit a value (``{n:05d}`` with ``n: "big"``)
    would otherwise crash the sweep at that point, after the points before it
    had already run.
    """
    known = set(grid) | BUILTIN_PLACEHOLDER_NAMES
    for bench in benches:
        try:
            fields = template_fields(bench.cmd)
        except ValueError as e:
            raise ValueError(f"Benchmark '{bench.name}' cmd {bench.cmd!r} cannot be expanded: {e}") from None
        missing = sorted(fields - known)
        if missing:
            grid_keys = ", ".join(sorted(grid)) or "(none)"
            builtins = ", ".join(sorted(BUILTIN_PLACEHOLDER_NAMES))
            raise ValueError(
                f"Benchmark '{bench.name}' cmd references unknown placeholder(s): "
                f"{', '.join(missing)}. Available grid keys: {grid_keys}. "
                f"Built-in placeholders: {builtins}"
            )
        # Unreferenced axes cannot affect this command. Avoid checking the
        # same command once per combination of those axes.
        keys = [key for key in grid if key in fields]
        for combo in product(*(grid[key] for key in keys)):
            params = dict(zip(keys, combo))
            try:
                split_command(format_cmd(bench.cmd, params))
            except (KeyError, IndexError, ValueError, TypeError, AttributeError) as e:
                raise ValueError(
                    f"Benchmark '{bench.name}' cmd {bench.cmd!r} cannot be expanded "
                    f"at grid point {params}: {e}"
                ) from None


#: Grid axis names a summary already uses for something else.  An axis with one
#: of these names would be read back as a status count, dropping it from the
#: grid point's identity and joining unrelated rows in `compare`.  Mirrors
#: `summarize.NON_KEY_COLUMNS` and `METRIC_SUFFIXES`, kept separate so loading a
#: config does not import pandas.
RESERVED_AXIS_NAMES = frozenset(
    {"bench", "time_source", "ok", "failed", "timeout", "error", "skipped", "retried"}
    | {"_tembench_point", "_group_all", "_series", "_series_label"}
    # Fields of a trial record, which a grid axis would collide with when the
    # records are flattened into a table.
    | {"ts", "status", "rc", "wall_ms", "reported_ms", "peak_rss_mb", "stdout",
       "stderr", "cmd", "params", "metric", "attempts", "time_ms"}
)
_METRIC_SUFFIXES = ("_median", "_mean", "_count", "_p10", "_p90")


def _validate_grid(path: Path, grid: Any) -> Dict[str, List[Any]]:
    """Require a mapping of axis name to a non-empty list of values."""
    if grid is None:
        return {}
    if not isinstance(grid, dict):
        raise ValueError(f"{path}: grid must be a mapping of axis name to a list of values")
    for key, values in grid.items():
        if not key.strip():
            raise ValueError(f"{path}: grid axis names must not be blank")
        # A bare string is iterable, so it would be swept one character at a time.
        if not isinstance(values, list):
            raise ValueError(
                f"{path}: grid.{key} must be a list of values (got {values!r}); "
                f"write it as [{values!r}] for a single value"
            )
        if key in RESERVED_AXIS_NAMES or key.endswith(_METRIC_SUFFIXES):
            raise ValueError(
                f"{path}: grid axis name {key!r} is reserved for summary columns; "
                "rename it"
            )
        for value in values:
            # A grid value is one command argument and one table cell.
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                raise ValueError(
                    f"{path}: grid.{key} values must be numbers or strings "
                    f"(got {value!r}); quote a value to pass it as text"
                )
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(f"{path}: grid.{key} numbers must be finite (got {value!r})")
    empty_axes = sorted(str(key) for key, values in grid.items() if not values)
    if empty_axes:
        raise ValueError(
            f"{path}: grid key(s) with no values would produce an empty sweep: "
            f"{', '.join(empty_axes)}"
        )
    return grid


def _check_type(name: str, value: Any, kinds: tuple[type, ...], label: str) -> None:
    # bool is an int subclass, so `repeats: true` would otherwise pass as 1.
    if isinstance(value, bool) and bool not in kinds:
        raise ValueError(f"limits.{name} must be {label} (got {value!r})")
    if not isinstance(value, kinds):
        raise ValueError(f"limits.{name} must be {label} (got {value!r})")


def _validate_limits(limits: Limits) -> None:
    """Reject limit values that cannot produce a usable measurement."""
    for name in ("warmups", "repeats", "workers"):
        _check_type(name, getattr(limits, name), (int,), "a whole number")
    for name in ("prune_on_timeout", "shuffle"):
        # YAML reads `"false"` as a string, and any non-empty string is truthy.
        _check_type(name, getattr(limits, name), (bool,), "true or false")
    _check_type("rss_poll_interval_sec", limits.rss_poll_interval_sec, (int, float), "a number")
    if limits.timeout_sec is not None:
        _check_type("timeout_sec", limits.timeout_sec, (int, float), "a number")
    if not 0 < limits.rss_poll_interval_sec < math.inf:
        raise ValueError(
            "limits.rss_poll_interval_sec must be positive and finite "
            f"(got {limits.rss_poll_interval_sec})"
        )
    if limits.growth_key is not None and not isinstance(limits.growth_key, str):
        raise ValueError(f"limits.growth_key must be a grid axis name (got {limits.growth_key!r})")
    if limits.metric not in METRICS:
        raise ValueError(
            f"limits.metric must be one of: {', '.join(METRICS)} (got {limits.metric!r})"
        )
    if limits.repeats < 1:
        raise ValueError(f"limits.repeats must be at least 1 (got {limits.repeats})")
    if limits.warmups < 0:
        raise ValueError(f"limits.warmups must not be negative (got {limits.warmups})")
    if limits.workers < 1:
        raise ValueError(f"limits.workers must be at least 1 (got {limits.workers})")
    if limits.timeout_sec is not None and not 0 < limits.timeout_sec < math.inf:
        raise ValueError(
            f"limits.timeout_sec must be positive and finite when set (got {limits.timeout_sec})"
        )


def _load_benchmark(path: Path, entry: Any) -> Benchmark:
    if not isinstance(entry, dict):
        raise ValueError(f"{path}: each benchmark must be a mapping with name and cmd")
    unknown = sorted(set(entry) - set(Benchmark.__dataclass_fields__))
    if unknown:
        raise ValueError(
            f"{path}: benchmark {entry.get('name', '?')!r} has unknown key(s): "
            f"{', '.join(unknown)}"
        )
    for required in ("name", "cmd"):
        if not isinstance(entry.get(required), str) or not entry[required].strip():
            raise ValueError(f"{path}: every benchmark needs a non-empty {required!r}")
    name = entry["name"]
    for optional in ("build", "workdir"):
        if entry.get(optional) is not None and not isinstance(entry[optional], str):
            raise ValueError(f"{path}: benchmark {name!r} {optional} must be a string")
        if entry.get(optional) and "\0" in entry[optional]:
            raise ValueError(f"{path}: benchmark {name!r} {optional} contains a NUL character")
    env = entry.get("env")
    if env is None:
        env = {}
    if not isinstance(env, dict):
        raise ValueError(f"{path}: benchmark {name!r} env must be a mapping")
    return Benchmark(**{**entry, "env": {k: _env_value(path, name, k, v) for k, v in env.items()}})


def _env_value(path: Path, bench: str, key: str, value: object) -> str:
    """Render an env value as the string the child will see.

    A subprocess environment holds only strings, but YAML reads `1` as an int,
    `true` as a bool, and an empty value as null.
    """
    if not key.strip() or "=" in key or "\0" in key:
        raise ValueError(f"{path}: benchmark {bench!r} has an invalid env key {key!r}")
    if isinstance(value, str) and "\0" in value:
        raise ValueError(f"{path}: benchmark {bench!r} env.{key} contains a NUL character")
    if value is None:
        raise ValueError(
            f"{path}: benchmark {bench!r} env.{key} has no value; write \"\" for an empty string"
        )
    if isinstance(value, bool):
        return "true" if value else "false"
    if not isinstance(value, (str, int, float)):
        raise ValueError(f"{path}: benchmark {bench!r} env.{key} must be a string or number")
    return str(value)


def load_config(path: Path) -> Config:
    data = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=_ConfigLoader)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a YAML mapping at the top level")

    unknown = sorted(set(data) - set(Config.__dataclass_fields__))
    if unknown:
        raise ValueError(f"{path}: unknown top-level key(s): {', '.join(unknown)}")
    entries = data.get("benchmarks")
    if entries is not None and not isinstance(entries, list):
        raise ValueError(f"{path}: benchmarks must be a list of mappings with name and cmd")
    benches = [_load_benchmark(path, b) for b in entries or []]
    if not benches:
        raise ValueError(f"{path}: no benchmarks defined")
    names = [bench.name for bench in benches]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        # Results are keyed by name, so two benchmarks sharing one would be
        # silently merged into a single series.
        raise ValueError(f"{path}: benchmark names must be unique: {', '.join(duplicates)}")

    grid = _validate_grid(path, data.get("grid"))

    limits_data = data.get("limits")
    if limits_data is None:
        limits_data = {}
    if not isinstance(limits_data, dict):
        raise ValueError(f"{path}: limits must be a mapping")
    unknown = sorted(set(limits_data) - set(Limits.__dataclass_fields__))
    if unknown:
        raise ValueError(
            f"{path}: unknown limits key(s): {', '.join(unknown)}. "
            f"Known keys: {', '.join(Limits.__dataclass_fields__)}"
        )
    limits = Limits(**limits_data)
    pin_cpu = data.get("pin_cpu", None)
    if pin_cpu is not None and (isinstance(pin_cpu, bool) or not isinstance(pin_cpu, int) or pin_cpu < 0):
        raise ValueError(f"{path}: pin_cpu must be a CPU index (got {pin_cpu!r})")
    _validate_limits(limits)
    _validate_cmd_templates(benches, grid)
    return Config(benchmarks=benches, grid=grid, limits=limits, pin_cpu=pin_cpu)
