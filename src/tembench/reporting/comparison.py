"""Comparison helpers and HTML comparison report."""

from __future__ import annotations

import html
import math
from pathlib import Path
from typing import Optional, cast

import pandas as pd

from .. import PROJECT_URL
from ..summarize import TIME_COLUMN_PREFERENCE, TIME_SOURCE_COL, grid_columns, read_summary_csv
from ..system import get_system_info
from .formatting import (
    _fmt_val,
    _sort_value,
    _stat_card,
    _table_html,
    column_label,
    format_number,
    format_pct,
)
from .resources import render_page


def _key_columns(current: pd.DataFrame, baseline: pd.DataFrame) -> list[str]:
    """Infer the columns that identify a grid point in both summaries.

    Assuming fixed names would join unrelated rows into a cartesian product for
    any sweep named differently, and silently report the resulting nonsense as
    regressions.
    """
    shared = [c for c in current.columns if c in baseline.columns]
    return grid_columns(shared)


#: Why a row's verdict could not come from its timings.  Each one fails the
#: comparison: CI must not pass a grid point it could not actually check.
MISSING_CURRENT = "missing in current"
NO_TIMING = "no successful trial"
SOURCE_CHANGED = "timing source changed"

#: What each problem means, for readers of the comparison report.
PROBLEM_EXPLANATIONS = {
    MISSING_CURRENT: "the current summary has no row for this grid point at all — "
    "the benchmark, or this input size, was not run.",
    NO_TIMING: "the current run has a row, but no trial succeeded: every one failed, "
    "timed out or was skipped.",
    SOURCE_CHANGED: "one side self-reported its duration and the other measured wall "
    "clock, and the two summaries do not both give a wall time for this point.",
}

_MEMORY_METRICS = ("peak_rss_mb_median", "peak_rss_mb_mean")
METRIC_SUFFIXES = ("_current", "_baseline", "_delta", "_delta_pct", "_regression")
_RESULT_COLUMNS = {
    f"{metric}{suffix}"
    for metric in (*TIME_COLUMN_PREFERENCE, *_MEMORY_METRICS)
    for suffix in METRIC_SUFFIXES
} | {"problem", "compared_on"}


def _validate_threshold(threshold_pct: float) -> None:
    if not math.isfinite(threshold_pct) or threshold_pct < 0:
        raise ValueError("The regression threshold must be a finite, non-negative percentage.")


def _measurement(values: pd.Series) -> pd.Series:
    """Keep absent measurements distinct from malformed or impossible values."""
    numbers = pd.to_numeric(values, errors="coerce").astype(float)
    if (values.notna() & ~numbers.between(0, float("inf"), inclusive="left")).any():
        raise ValueError(f"{values.name} must contain finite, non-negative numbers or empty cells.")
    return numbers


def compare_summaries(
    current_csv: Path | pd.DataFrame,
    baseline_csv: Path | pd.DataFrame,
    threshold_pct: float = 5.0,
) -> pd.DataFrame:
    """Compare results on shared grid columns that uniquely identify each point."""
    _validate_threshold(threshold_pct)
    current = current_csv if isinstance(current_csv, pd.DataFrame) else read_summary_csv(current_csv)
    baseline = (
        baseline_csv if isinstance(baseline_csv, pd.DataFrame) else read_summary_csv(baseline_csv)
    )

    group_cols = _key_columns(current, baseline)
    if not group_cols:
        return pd.DataFrame()
    conflicts = _RESULT_COLUMNS.intersection(group_cols)
    if conflicts:
        raise ValueError(f"Grid columns conflict with comparison output: {', '.join(sorted(conflicts))}.")
    for name, summary in (("current", current), ("baseline", baseline)):
        if summary.duplicated(group_cols).any():
            raise ValueError(
                f"The shared grid columns ({', '.join(group_cols)}) do not uniquely identify "
                f"rows in the {name} summary. Use matching grid axes and one row per point."
            )

    # Only one duration decides pass/fail.  A summary can carry both a
    # self-reported and a wall-clock family, and wall clock includes process
    # startup — letting it raise regressions too would both double-count and
    # turn ordinary startup jitter into failures.
    comparable = [m for m in TIME_COLUMN_PREFERENCE if m in current and m in baseline]
    if not comparable:
        return pd.DataFrame()
    decisive = comparable[0]
    memory = [m for m in _MEMORY_METRICS if m in current and m in baseline]
    shared = [*group_cols, *comparable, *memory]
    if TIME_SOURCE_COL in current and TIME_SOURCE_COL in baseline:
        shared.append(TIME_SOURCE_COL)
    merged = current[shared].merge(
        baseline[shared],
        on=group_cols,
        suffixes=("_current", "_baseline"),
        how="outer",
        indicator=True,
    )
    result_cols = list(group_cols)

    # A row whose canonical duration came from different sources on the two
    # sides (one self-reported, one wall clock) cannot be compared on it: the
    # gap would be process startup, not a change in the code.  Such rows fall
    # back to wall clock if both sides measured it.
    source_cols = (f"{TIME_SOURCE_COL}_current", f"{TIME_SOURCE_COL}_baseline")
    source_changed = pd.Series(False, index=merged.index)
    if TIME_SOURCE_COL in shared:
        source_changed = (
            merged[source_cols[0]].notna()
            & merged[source_cols[1]].notna()
            & (merged[source_cols[0]] != merged[source_cols[1]])
        )

    for metric in [*comparable, *memory]:
        curr_col, base_col = f"{metric}_current", f"{metric}_baseline"
        merged[curr_col] = _measurement(merged[curr_col])
        merged[base_col] = _measurement(merged[base_col])
        delta = merged[curr_col] - merged[base_col]
        # A percentage relative to zero is undefined. Keep the absolute change
        # so the verdict can still distinguish a slowdown from a tie.
        delta_pct = delta / merged[base_col].replace(0, float("nan")) * 100
        if metric.startswith("time_ms"):
            delta = delta.mask(source_changed)
            delta_pct = delta_pct.mask(source_changed)
        merged[f"{metric}_delta"] = delta
        merged[f"{metric}_delta_pct"] = delta_pct
        result_cols.extend([curr_col, base_col, f"{metric}_delta", f"{metric}_delta_pct"])

    wall_metric = decisive.replace("time_ms", "wall_ms")
    # A wall-only comparison already uses the same source on both sides.
    switched = source_changed & (wall_metric != decisive)
    use_wall = pd.Series(False, index=merged.index)
    if switched.any() and wall_metric in comparable:
        use_wall = (
            switched
            & merged[f"{decisive}_current"].notna()
            & merged[f"{decisive}_baseline"].notna()
            & merged[f"{wall_metric}_current"].notna()
            & merged[f"{wall_metric}_baseline"].notna()
        )
        merged["compared_on"] = decisive.rsplit("_", 1)[0]
        merged.loc[use_wall, "compared_on"] = "wall_ms"
        merged.loc[switched & ~use_wall, "compared_on"] = ""
        result_cols.append("compared_on")

    # A grid point the baseline measured but the current run did not is a
    # failure, not a pass: NaN > threshold is False, so without this a point
    # that stopped working entirely would sail through.  A point the baseline
    # never measured has nothing to regress against.
    measured_before = merged[f"{decisive}_baseline"].notna()
    problem = pd.Series("", index=merged.index)
    problem[merged["_merge"] == "right_only"] = MISSING_CURRENT
    problem[(merged["_merge"] == "both") & merged[f"{decisive}_current"].isna()] = NO_TIMING
    problem[switched & ~use_wall & (problem == "")] = SOURCE_CHANGED
    problem[~measured_before] = ""
    merged["problem"] = problem
    judged = _verdicts(merged, decisive, threshold_pct)
    merged[f"{decisive}_regression"] = _regressions(judged)
    result_cols.extend([f"{decisive}_regression", "problem"])
    return merged[result_cols].reset_index(drop=True)


def comparison_tally(comparison_df: pd.DataFrame, threshold_pct: float) -> dict[str, int]:
    """Count compared configurations, regressions, and improvements.

    Everything is counted on the single decisive metric.  Summing over every
    `_delta_pct` column would tally one faster configuration once per metric it
    happens to carry, letting a run report more wins than it compared.
    """
    return _tally(verdicts(comparison_df, threshold_pct))


def _regressions(judged: pd.DataFrame) -> pd.Series:
    return judged["verdict"].isin(["slower", *PROBLEM_EXPLANATIONS])


def _tally(judged: pd.DataFrame) -> dict[str, int]:
    kinds = judged.get("verdict", pd.Series(dtype=str))
    problems = int(kinds.isin(PROBLEM_EXPLANATIONS).sum())
    return {
        "compared": int(kinds.isin(["slower", "faster", "unchanged"]).sum()),
        "regressions": int((kinds == "slower").sum()) + problems,
        "improvements": int((kinds == "faster").sum()),
        "unmeasured": problems,
    }


def comparison_keys(comparison_df: pd.DataFrame) -> list[str]:
    """The grid columns identifying each row of a comparison."""
    return [c for c in comparison_df.columns if c not in _RESULT_COLUMNS]


def decisive_metric(comparison_df: pd.DataFrame) -> str | None:
    """The one duration column the verdicts rest on."""
    return next(
        (m for m in TIME_COLUMN_PREFERENCE if f"{m}_regression" in comparison_df.columns),
        None,
    )


def verdicts(comparison_df: pd.DataFrame, threshold_pct: float) -> pd.DataFrame:
    """One verdict per row, with the change, current and baseline it rests on.

    Rows that fell back to wall clock (the timing source switched) are judged,
    and so shown, on wall clock.
    """
    _validate_threshold(threshold_pct)
    metric = decisive_metric(comparison_df)
    if metric is None:
        return pd.DataFrame(index=comparison_df.index)
    return _verdicts(comparison_df, metric, threshold_pct)


def _verdicts(comparison_df: pd.DataFrame, metric: str, threshold_pct: float) -> pd.DataFrame:
    def values(field: str) -> pd.Series:
        series = comparison_df[f"{metric}_{field}"]
        if "compared_on" not in comparison_df:
            return series
        wall = metric.replace("time_ms", "wall_ms")
        return series.mask(comparison_df["compared_on"] == "wall_ms", comparison_df[f"{wall}_{field}"])

    pct, current, baseline = values("delta_pct"), values("current"), values("baseline")
    problem = comparison_df.get("problem", pd.Series("", index=comparison_df.index)).fillna("")
    verdict = pd.Series("unchanged", index=comparison_df.index)
    # Ignore floating-point noise at the exact boundary, but keep the CSV
    # values unrounded. A 5.001% change exceeds a 5% threshold.
    change = pct.round(12)
    verdict[(change > threshold_pct) | ((baseline == 0) & (current > 0))] = "slower"
    verdict[change < -threshold_pct] = "faster"
    verdict[baseline.isna()] = "new"
    verdict[baseline.isna() & current.isna()] = "unmeasured"
    verdict[problem != ""] = problem[problem != ""]
    return pd.DataFrame(
        {"verdict": verdict, "delta_pct": pct, "current": current, "baseline": baseline}
    )


VERDICT_TEXT = {
    "slower": "Slower",
    "faster": "Faster",
    "unchanged": "Unchanged",
    "new": "New",
    "unmeasured": "Never measured",
    MISSING_CURRENT: "Missing",
    NO_TIMING: "No timing",
    SOURCE_CHANGED: "Not comparable",
}
_VERDICT_CLASS = {
    "slower": "bad",
    "faster": "good",
    "unchanged": "neutral",
    "new": "neutral",
    "unmeasured": "neutral",
}
#: Verdicts that fail the comparison come first.
_VERDICT_ORDER = {MISSING_CURRENT: 0, NO_TIMING: 0, SOURCE_CHANGED: 0, "slower": 1}
_NA = '<span class="na">—</span>'


def _verdict_table(
    comparison_df: pd.DataFrame, verdict: pd.DataFrame, keys: list[str], metric: str, threshold_pct: float
) -> str:
    """The headline table: what changed and by how much, worst first.

    A grid column with a single value is named once above the table rather
    than repeated on every row, so the verdict stays in view on a phone.
    """
    name, unit = _split_label(column_label(metric))
    shared = [k for k in keys if len(keys) > 1 and comparison_df[k].nunique(dropna=False) == 1]
    keys = [k for k in keys if k not in shared]
    order = (
        pd.DataFrame(
            {
                "rank": verdict["verdict"].map(_VERDICT_ORDER).fillna(2),
                "pct": -verdict["delta_pct"].fillna(0),
            }
        )
        .sort_values(["rank", "pct"], kind="stable")
        .index
    )
    esc = html.escape
    rows = []
    for i in order:
        kind = str(verdict.at[i, "verdict"])
        badge_cls = _VERDICT_CLASS.get(kind, "bad")
        cells = [
            f"<td{_sort_value(comparison_df.at[i, k], len(verdict))}>{_fmt_val(comparison_df.at[i, k], k)}</td>"
            for k in keys
        ]
        cells.append(
            f'<td><span class="badge {badge_cls}">{esc(VERDICT_TEXT.get(kind, kind))}</span></td>'
        )
        pct = cast(float, verdict.at[i, "delta_pct"])
        # Only the decisive change is coloured, and only when it decided.
        tone = {"slower": " bad", "faster": " good"}.get(kind, "")
        change = format_pct(pct) if pd.notna(pct) else _NA
        if tone and pd.notna(pct) and round(abs(pct), 1) <= threshold_pct:
            change = f"{pct:+.12g}%"
        cells.append(f'<td class="num delta{tone}"{_sort_value(pct, len(verdict))}>{change}</td>')
        for column in ("current", "baseline"):
            value = cast(float, verdict.at[i, column])
            shown = format_number(value) if pd.notna(value) else _NA
            cells.append(f'<td class="num"{_sort_value(value, len(verdict))}>{shown}</td>')
        rows.append(f"<tr>{''.join(cells)}</tr>")
    head = "".join(f"<th>{esc(column_label(k))}</th>" for k in keys)
    head += (
        '<th>Verdict</th><th class="num">Change</th>'
        f'<th class="num">Current{esc(unit)}</th><th class="num">Baseline{esc(unit)}</th>'
    )
    scope = "".join(
        f"; every row has {esc(column_label(k))} = {esc(str(comparison_df[k].iloc[0]))}"
        for k in shared
    )
    note = ""
    if (verdict["baseline"] == 0).any():
        note = " A zero baseline has no percentage change. Any increase counts as slower."
    return (
        f'<p class="desc">Judged on {esc(name.lower())}, worst first{scope}.{note}</p>'
        '<div class="table-wrap"><table class="data-table">'
        f"<thead><tr>{head}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


def _split_label(text: str) -> tuple[str, str]:
    """("Median time", " (ms)") from "Median time (ms)"."""
    if text.endswith(")") and " (" in text:
        cut = text.rindex(" (")
        return text[:cut], text[cut:]
    return text, ""


def _problem_section(comparison_df: pd.DataFrame, keys: list[str]) -> str:
    """The grid points that could not be checked, and why each one fails."""
    if "problem" not in comparison_df.columns:
        return ""
    problems = comparison_df[comparison_df["problem"].fillna("") != ""]
    if problems.empty:
        return ""
    reasons = "".join(
        f"<li><strong>{html.escape(VERDICT_TEXT[p])}</strong> — "
        f"{html.escape(PROBLEM_EXPLANATIONS[p])}</li>"
        for p in sorted(set(problems["problem"]))
        if p in PROBLEM_EXPLANATIONS
    )
    return f"""
    <section class="section callout bad">
      <h2>{len(problems)} grid point(s) could not be checked</h2>
      <p class="desc">The baseline measured these, but the current run produced no
        comparable timing. Each one fails the comparison: a benchmark that stopped
        working must not pass as unchanged.</p>
      <ul class="reasons">{reasons}</ul>
      {_table_html(problems[keys + ["problem"]])}
    </section>"""


def generate_comparison_report(
    comparison_df: pd.DataFrame,
    title: str = "TempoBench Comparison Report",
    threshold_pct: float = 5.0,
    output_path: Optional[Path] = None,
    current_name: str | None = None,
    baseline_name: str | None = None,
    offline: bool = False,
) -> str:
    """Generate an HTML comparison report.

    It leads with the verdict, then the configurations that decided it; every
    other metric is folded away below.
    """
    # Imported here: the plotting package imports this one for its labels.
    from ..plotting.comparison import plot_deltas
    from ..plotting.save import chart_sections

    verdict = verdicts(comparison_df, threshold_pct)
    tally = _tally(verdict)
    unmeasured = tally["unmeasured"]
    slower = tally["regressions"] - unmeasured
    keys = comparison_keys(comparison_df)
    metric = decisive_metric(comparison_df)

    failed = tally["regressions"] > 0
    parts = []
    if slower:
        parts.append(f"{slower} slower than the baseline")
    if unmeasured:
        parts.append(f"{unmeasured} could not be checked")
    banner = (
        f"{tally['regressions']} regression(s) detected: " + " + ".join(parts)
        if failed
        else "No regressions detected among the configurations compared"
    )
    if not failed and not tally["compared"]:
        failed = True
        banner = "No configurations could be compared. The baseline has no measurements."
    cards = [
        _stat_card(str(tally["compared"]), "Compared"),
        _stat_card(str(slower), "Slower", "err" if slower else "ok"),
        _stat_card(str(tally["improvements"]), "Faster", "ok" if tally["improvements"] else ""),
    ]
    if unmeasured:
        cards.append(_stat_card(str(unmeasured), "Could not be checked", "err"))

    sections = [
        f'<div class="status-banner {"fail" if failed else "pass"}" role="status">'
        f"{html.escape(banner)}</div>",
        f'<section class="section"><div class="stat-grid">{"".join(cards)}</div></section>',
        _problem_section(comparison_df, keys),
    ]
    specs: list[dict] = []
    if metric is not None:
        # A Python caller can regenerate the report with a different threshold.
        comparison_df = comparison_df.assign(**{f"{metric}_regression": _regressions(verdict)})
        charts_html, specs = chart_sections(
            [plot_deltas(comparison_df, verdict, keys, threshold_pct)]
        )
        sections.append(charts_html)
        sections.append(
            '<section class="section"><h2>Configurations</h2>'
            f"{_verdict_table(comparison_df, verdict, keys, metric, threshold_pct)}</section>"
        )
    sections.append(
        '<section class="section"><details><summary>Every metric, side by side</summary>'
        f"{_table_html(comparison_df)}</details></section>"
    )

    esc = html.escape
    meta = f"Regression threshold {threshold_pct:g}%"
    if current_name and baseline_name:
        meta = f"{esc(current_name)} against baseline {esc(baseline_name)} · {meta}"
    page = render_page(
        title=title,
        kind="Comparison",
        meta=meta,
        body="\n".join(s for s in sections if s),
        specs=specs,
        offline=offline,
        footer=f'Generated by <a href="{PROJECT_URL}">TempoBench</a> · '
        f"{esc(str(get_system_info()['timestamp']))}",
    )

    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(page, encoding="utf-8")

    return page
