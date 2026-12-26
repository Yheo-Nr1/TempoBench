from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import List

import pandas as pd

from .config import RESERVED_AXIS_NAMES

#: Column holding the duration that summaries, plots and complexity fits use.
TIME_COL = "time_ms"
#: Column naming where each group's canonical duration came from.
TIME_SOURCE_COL = "time_source"
#: Internal column numbering the grid points while a summary is built.
_GROUP_ID = "_tembench_point"

#: Summary columns that may carry a duration, best first.  Summaries written by
#: older versions of TempoBench only have the ``wall_ms_*`` family, so consumers
#: fall through the list rather than assuming a single name.
TIME_COLUMN_PREFERENCE = (
    "time_ms_median",
    "wall_ms_median",
    "time_ms_mean",
    "wall_ms_mean",
)


def read_summary_csv(path: Path) -> pd.DataFrame:
    """Read CSV without turning labels like "NA", "null" or "None" into missing keys.

    TempoBench writes unavailable measurements as empty cells. Benchmark
    names are always text, even when a name consists only of digits.
    """
    return pd.read_csv(path, keep_default_na=False, na_values=[""], dtype={"bench": str})


def preferred_time_column(columns) -> str | None:
    """Return the best available duration column, or None if there is none."""
    available = set(columns)
    return next((c for c in TIME_COLUMN_PREFERENCE if c in available), None)


#: Suffixes that mark a summary column as an aggregated measurement rather than
#: part of the grid point's identity.
METRIC_SUFFIXES = ("_median", "_mean", "_count", "_p10", "_p90")
#: Bare columns that describe a result rather than identify a grid point.
NON_KEY_COLUMNS = frozenset(
    {TIME_SOURCE_COL, "ok", "failed", "timeout", "error", "skipped", "retried"}
)


def count_column_for(value_column: str) -> str | None:
    """Name of the column holding how many trials produced `value_column`.

    Summary columns are `<metric>_<aggregate>`, so the sample count for
    `time_ms_median` lives in `time_ms_count`.
    """
    for suffix in METRIC_SUFFIXES:
        if suffix != "_count" and value_column.endswith(suffix):
            return value_column[: -len(suffix)] + "_count"
    return None


def spread_columns_for(value_column: str) -> tuple[str, str] | None:
    """Names of the percentile columns bracketing `value_column`.

    The gap between them says how repeatable the measurement was, which is the
    only evidence in a summary that the machine was busy while it was taken.
    """
    for suffix in METRIC_SUFFIXES:
        if suffix in ("_count", "_p10", "_p90") or not value_column.endswith(suffix):
            continue
        stem = value_column[: -len(suffix)]
        return f"{stem}_p10", f"{stem}_p90"
    return None


def grid_columns(columns) -> list[str]:
    """Return the summary columns that identify a grid point.

    The grid is user-defined, so the sweep axes have to be recovered from the
    data rather than assumed: `n` and `impl` are only what the bundled examples
    happen to be called.
    """
    return [
        str(c)
        for c in columns
        if not str(c).endswith(METRIC_SUFFIXES) and str(c) not in NON_KEY_COLUMNS
    ]


def infer_x_column(df: pd.DataFrame) -> str | None:
    """Guess which grid axis is the input size.

    The input size is the axis a complexity fit is taken over, so it must be
    numeric and is normally the one swept most widely.  A column literally named
    ``n`` wins outright, since that is the documented convention.
    """
    candidates = [c for c in grid_columns(df.columns) if c != "bench"]
    if "n" in candidates:
        return "n"
    numeric = [
        c
        for c in candidates
        if pd.api.types.is_numeric_dtype(df[c]) and df[c].nunique(dropna=True) > 1
    ]
    if not numeric:
        return None
    return max(numeric, key=lambda c: df[c].nunique(dropna=True))


def infer_series_column(df: pd.DataFrame, x: str | None) -> str | None:
    """Guess which grid axis separates the series being compared.

    That is whatever is left once the input-size axis is spoken for — the
    variants held side by side at each size.
    """
    candidates = [c for c in grid_columns(df.columns) if c not in {x, "bench"}]
    if "impl" in candidates:
        return "impl"
    varying = [c for c in candidates if df[c].nunique(dropna=True) > 1]
    if not varying:
        return candidates[0] if candidates else None
    # Prefer a categorical axis, then the one with the fewest distinct values:
    # a handful of named variants reads better than a second numeric sweep.
    non_numeric = [c for c in varying if not pd.api.types.is_numeric_dtype(df[c])]
    pool = non_numeric or varying
    return min(pool, key=lambda c: df[c].nunique(dropna=True))


@dataclass
class ReadDiagnostics:
    """Track damaged records without keeping a second copy of the input."""

    skipped: int = 0
    first_bad_line: int | None = None

    def message(self) -> str:
        return f"Skipped {self.skipped} malformed record(s), first at line {self.first_bad_line}."


def iter_jsonl(path: Path, diagnostics: ReadDiagnostics | None = None) -> Iterator[dict]:
    """Yield intact trial records, including those after a damaged line."""
    with Path(path).open("rb") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                row = None
            if isinstance(row, dict):
                params = row.get("params", {})
                if (
                    isinstance(params, dict)
                    and not RESERVED_AXIS_NAMES.intersection(params)
                    and all(not k.endswith(METRIC_SUFFIXES) and not isinstance(v, (list, dict)) for k, v in params.items())
                    and isinstance(row.get("status", "ok"), str)
                    and row.get("status", "ok") in {"ok", "failed", "error", "skipped", "timeout", "retried"}
                    and not isinstance(row.get("bench"), (list, dict))
                ):
                    yield row
                    continue
            if diagnostics is not None:
                diagnostics.skipped += 1
                if diagnostics.first_bad_line is None:
                    diagnostics.first_bad_line = number


def read_jsonl(path: Path) -> List[dict]:
    """Return all valid records. Use iter_jsonl for a streaming reader."""
    return list(iter_jsonl(path))


def trial_frame(
    path: Path,
    *,
    successes_only: bool = False,
    bench: str | None = None,
    extra_metric: str | None = None,
    diagnostics: ReadDiagnostics | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Project trials onto grid keys and measurements before loading into pandas.

    Command lines and output tails can dwarf the measurements. They belong
    neither in an aggregate nor in the data embedded in a shared dashboard.
    """
    fields = ["bench", "status", "metric", "wall_ms", "reported_ms", "peak_rss_mb"]
    keys: dict[str, None] = {}
    records = []
    for row in iter_jsonl(path, diagnostics):
        if successes_only and row.get("status") != "ok":
            continue
        if bench is not None and str(row.get("bench")) != bench:
            continue
        params = row.get("params", {})
        for key in params:
            keys[key] = None
        # A requested extra metric may also be a grid axis, e.g. "rep".
        # The runner's checkpoint metadata must never replace a grid value.
        record = {**params, **{c: row[c] for c in fields if c in row}}
        if extra_metric and extra_metric not in record and extra_metric in row:
            record[extra_metric] = row[extra_metric]
        for field in ("wall_ms", "reported_ms", "peak_rss_mb"):
            if isinstance(record.get(field), bool):
                record[field] = None
        records.append(record)

    df = pd.DataFrame.from_records(records)
    for col in ("wall_ms", "reported_ms", "peak_rss_mb"):
        if col in df:
            values = pd.to_numeric(df[col], errors="coerce")
            df[col] = values.where((values >= 0) & (values < float("inf")))
    group_cols = (["bench"] if "bench" in df else []) + list(keys)
    return df, group_cols


def with_canonical_time(ok: pd.DataFrame, group_cols: List[str]) -> pd.DataFrame:
    """Attach the canonical duration column and record which metric it came from.

    A command may time its own hot section and print a ``TEMPOBENCH_MS`` marker,
    which excludes process startup from the measurement.  That reading is
    preferred only when every successful trial at the grid point supplied
    one. The fit separately checks for changes of source across input sizes.
    """
    ok = ok.copy(deep=False)
    wall = ok.get("wall_ms", pd.Series(float("nan"), index=ok.index))
    if "reported_ms" not in ok or ok.empty:
        ok[TIME_COL] = wall
        ok[TIME_SOURCE_COL] = "wall"
        return ok

    reported = ok["reported_ms"]
    if "metric" in ok.columns:
        # `limits.metric: wall` is the user saying not to trust the marker;
        # the reading is still kept in runs.jsonl, just not used.
        reported = reported.where(ok["metric"] != "wall")
    if group_cols:
        complete = reported.notna().groupby([ok[c] for c in group_cols], dropna=False).transform("all")
    else:
        complete = pd.Series(reported.notna().all(), index=ok.index)
    ok[TIME_COL] = reported.where(complete, wall)
    ok[TIME_SOURCE_COL] = complete.map({True: "reported", False: "wall"})
    return ok


def _drop_outliers(ok: pd.DataFrame, group_cols: List[str]) -> pd.DataFrame:
    """Remove Tukey-fence outliers within each exact grid point.

    Fences are computed per group so that larger input sizes are not discarded
    as "outliers" relative to smaller ones.
    """
    if ok.empty or TIME_COL not in ok.columns or not group_cols:
        return ok
    gb = ok.groupby(group_cols, dropna=False)[TIME_COL]
    q1 = gb.transform("quantile", q=0.25)
    q3 = gb.transform("quantile", q=0.75)
    iqr = q3 - q1
    return ok[(ok[TIME_COL] >= q1 - 1.5 * iqr) & (ok[TIME_COL] <= q3 + 1.5 * iqr)]


def summarize_runs(
    path: Path, include_outliers: bool = False, *, diagnostics: ReadDiagnostics | None = None
) -> pd.DataFrame:
    df, group_cols = trial_frame(path, diagnostics=diagnostics)
    if df.empty:
        return pd.DataFrame()
    if not group_cols:
        df = df.assign(_group_all="all")
        group_cols = ["_group_all"]

    # Each grid point gets an integer id, so aggregates join back on one plain
    # column rather than on grid values that may be missing or mixed-type.
    try:
        # Trials run in shuffled order; the summary reads best sorted by grid.
        gid = df.groupby(group_cols, dropna=False, sort=True).ngroup()
    except TypeError:  # an axis mixing numbers and strings has no order
        gid = df.groupby(group_cols, dropna=False, sort=False).ngroup()
    df = df.assign(**{_GROUP_ID: gid})

    ok = df[df["status"] == "ok"] if "status" in df.columns else df
    ok = with_canonical_time(ok, [_GROUP_ID])
    if not include_outliers:
        ok = _drop_outliers(ok, [_GROUP_ID])

    # Use pandas' grouped reductions rather than a Python callback for each
    # percentile at each grid point. Preserve the existing CSV column order.
    grouped = ok.groupby(_GROUP_ID)
    columns = {}
    for col in (TIME_COL, "wall_ms", "peak_rss_mb"):
        if col not in ok:
            continue
        metric = grouped[col]
        columns[f"{col}_median"] = metric.median()
        columns[f"{col}_mean"] = metric.mean()
        if col != "peak_rss_mb":
            columns[f"{col}_count"] = metric.count()
            columns[f"{col}_p10"] = metric.quantile(0.1)
            columns[f"{col}_p90"] = metric.quantile(0.9)
    columns[TIME_SOURCE_COL] = grouped[TIME_SOURCE_COL].first()
    stats = pd.DataFrame(columns)

    # Every grid point that was attempted gets a row, even one where no trial
    # succeeded.  Dropping it would make a point that stopped working look like
    # a point that was never measured, and `compare` would pass it.
    g = df.drop_duplicates(_GROUP_ID).set_index(_GROUP_ID)[group_cols].sort_index()
    g = g.join(stats)

    # add counts of failures
    if "status" in df.columns:
        g = g.join(df.groupby([_GROUP_ID, "status"]).size().unstack(fill_value=0))

    g = g.reset_index(drop=True)
    if "_group_all" in g.columns:
        g = g.drop(columns=["_group_all"])
    return g
