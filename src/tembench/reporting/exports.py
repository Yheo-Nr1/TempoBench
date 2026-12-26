"""Write the HTML report and optional CI artifacts from the same comparison."""

from __future__ import annotations

import html
import json
import math
import re
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path

import pandas as pd

from ..summarize import read_summary_csv
from .comparison import (
    PROBLEM_EXPLANATIONS,
    SOURCE_CHANGED,
    VERDICT_TEXT,
    compare_summaries,
    comparison_keys,
    comparison_tally,
    decisive_metric,
    generate_comparison_report,
    verdicts,
)

_MARKDOWN_LIMIT = 10


@dataclass(frozen=True)
class _Point:
    """The JSON record for one configuration, also used by Markdown and JUnit."""

    keys: dict[str, object]
    metric: str | None
    verdict: str
    regression: bool
    current_ms: float | None
    baseline_ms: float | None
    delta_ms: float | None
    delta_pct: float | None

    @property
    def label(self) -> str:
        return ", ".join(f"{key}={value if value is not None else '∅'}" for key, value in self.keys.items())

    @property
    def change(self) -> str:
        if self.delta_pct is not None:
            return f"{self.delta_pct:+.12g}%"
        if self.delta_ms is not None:
            return f"{self.delta_ms:+.9g} ms"
        return "—"


def _number(value: float) -> float | None:
    return float(value) if pd.notna(value) and math.isfinite(value) else None


def _key(value: object) -> object:
    if pd.isna(value):
        return None
    # CSV readers infer a numeric type for a grid label like "inf".
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


def _points(df: pd.DataFrame, threshold: float) -> list[_Point]:
    metric = decisive_metric(df)
    if metric is None:
        raise ValueError("No duration column was compared.")
    judged = verdicts(df, threshold)
    points = []
    # Converting the grid separately preserves integer and boolean key types.
    for i, keys in enumerate(df[comparison_keys(df)].to_dict("records")):
        row = judged.iloc[i]
        kind = row["verdict"]
        current, baseline = _number(row["current"]), _number(row["baseline"])
        on_wall = "compared_on" in df and df.at[i, "compared_on"] == "wall_ms"
        used = metric.replace("time_ms", "wall_ms") if on_wall else metric
        # Both raw values can exist even if their timing sources are incompatible.
        delta = None
        if current is not None and baseline is not None and kind != SOURCE_CHANGED:
            delta = current - baseline
        points.append(_Point(
            keys={str(k): _key(v) for k, v in keys.items()},
            metric=None if kind == SOURCE_CHANGED else used,
            verdict=kind,
            regression=bool(df.at[i, f"{metric}_regression"]),
            current_ms=current,
            baseline_ms=baseline,
            delta_ms=delta,
            delta_pct=_number(row["delta_pct"]),
        ))
    return points


def _markdown_label(label: str) -> str:
    """Keep arbitrary grid labels on one line and inside their own table cell."""
    line = "".join(c for c in " ".join(label.split()) if c.isprintable())
    if len(line) > 180:
        line = line[:179] + "…"
    escaped = html.escape(line, quote=False)
    return re.sub(r"([\\|`*_\[\]~!#])", r"\\\1", escaped).replace("@", "&#64;")


def _ms(value: float | None) -> str:
    return "—" if value is None else f"{value:.9g}"


def _markdown(points: list[_Point], threshold: float, totals: dict[str, int]) -> str:
    failed = totals["regressions"]
    lines = [
        f"## TempoBench comparison · {'Failed' if failed else 'Passed'}",
        "",
        f"**{failed} {'regression' if failed == 1 else 'regressions'}** at a {threshold:g}% threshold. "
        f"{totals['compared']} compared, {failed - totals['unmeasured']} slower, "
        f"{totals['improvements']} faster, {totals['unmeasured']} could not be checked, "
        f"{totals['skipped']} without a baseline timing.",
    ]

    def order(point: _Point) -> tuple[int, float]:
        # A slowdown from zero has no percentage. Show it ahead of finite increases.
        rank = {"slower": 1, "faster": 2}.get(point.verdict, 0)
        return rank, -abs(point.delta_pct) if point.delta_pct is not None else -math.inf

    changes = sorted((p for p in points if p.regression or p.verdict == "faster"), key=order)
    if changes:
        lines.extend(["", "| Configuration | Verdict | Baseline (ms) | Current (ms) | Change |", "|---|---|---:|---:|---:|"])
        for p in changes[:_MARKDOWN_LIMIT]:
            lines.append(
                f"| {_markdown_label(p.label)} | {VERDICT_TEXT[p.verdict]} | "
                f"{_ms(p.baseline_ms)} | {_ms(p.current_ms)} | {p.change} |"
            )
        if len(changes) > _MARKDOWN_LIMIT:
            lines.extend(["", f"Showing {_MARKDOWN_LIMIT} of {len(changes)} changes. See the HTML report for all configurations."])
    return "\n".join(lines) + "\n"


def _junit(points: list[_Point], threshold: float, totals: dict[str, int]) -> bytes:
    suite = ET.Element(
        "testsuite", name="TempoBench", tests=str(len(points)), errors="0",
        failures=str(totals["regressions"]), skipped=str(totals["skipped"]),
    )
    for point in points:
        # ElementTree escapes markup but does not remove illegal XML 1.0 controls.
        label = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "�", point.label)
        case = ET.SubElement(suite, "testcase", classname="TempoBench", name=label)
        if point.regression:
            if point.verdict == "slower":
                message = (
                    f"{point.metric} increased from {_ms(point.baseline_ms)} to {_ms(point.current_ms)} ms "
                    f"({point.change}, threshold {threshold:g}%)."
                )
            else:
                message = PROBLEM_EXPLANATIONS[point.verdict]
            ET.SubElement(case, "failure", type=VERDICT_TEXT[point.verdict], message=message).text = message
        elif point.verdict in ("new", "unmeasured"):
            ET.SubElement(case, "skipped", message=f"{VERDICT_TEXT[point.verdict]} — no baseline timing")
    ET.indent(suite)
    return ET.tostring(suite, encoding="utf-8", xml_declaration=True) + b"\n"


def _summary(path: Path) -> pd.DataFrame:
    try:
        df = read_summary_csv(path)
    except pd.errors.EmptyDataError:
        df = pd.DataFrame()
    except (ValueError, OSError) as exc:
        raise ValueError(f"Cannot read summary {path}: {exc}") from exc
    if df.empty:
        raise ValueError(f"{path} has no rows. Use a summary with successful trials.")
    return df


def write_comparison_outputs(
    current: Path,
    baseline: Path,
    *,
    output: Path,
    threshold_pct: float = 5.0,
    output_csv: Path | None = None,
    output_json: Path | None = None,
    output_markdown: Path | None = None,
    output_junit: Path | None = None,
    offline: bool = False,
    current_name: str | None = None,
    baseline_name: str | None = None,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Compare two summaries and return the comparison and its tally.

    Regressions still produce every requested artifact. Invalid inputs and
    conflicting destinations raise ValueError before any output is written.
    """
    df = compare_summaries(_summary(current), _summary(baseline), threshold_pct)
    if df.empty:
        raise ValueError(
            "No comparable data found between current and baseline. "
            "The summaries must share at least one grid column and one duration column."
        )
    tally = comparison_tally(df, threshold_pct)
    if not tally["compared"] and not tally["regressions"]:
        raise ValueError("The baseline has no measurements. Use a baseline with at least one successful timing.")

    outputs = [p for p in (output, output_csv, output_json, output_markdown, output_junit) if p is not None]
    seen = {current.resolve(), baseline.resolve()}
    for path in outputs:
        if path.resolve() in seen or (path.exists() and any(p.exists() and p.samefile(path) for p in seen)):
            raise ValueError(f"Each output must have its own path, separate from the input summaries: {path}")
        if path.is_dir():
            raise ValueError(f"Expected a file path for comparison output, got a directory: {path}")
        seen.add(path.resolve())
    for path in outputs:
        path.parent.mkdir(parents=True, exist_ok=True)

    generate_comparison_report(
        df, threshold_pct=threshold_pct, output_path=output, offline=offline,
        current_name=current_name or (current.name if current.name != baseline.name else str(current)),
        baseline_name=baseline_name or (baseline.name if current.name != baseline.name else str(baseline)),
    )
    if output_csv is not None:
        df.to_csv(output_csv, index=False)
    if output_json or output_markdown or output_junit:
        points = _points(df, threshold_pct)
        skipped = len(points) - tally["compared"] - tally["unmeasured"]
        totals = {**tally, "points": len(points), "skipped": skipped}
        if output_json is not None:
            data = {
                "schema_version": 1,
                "threshold_pct": threshold_pct,
                "passed": tally["regressions"] == 0,
                "totals": totals,
                "points": [asdict(point) for point in points],
            }
            output_json.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")
        if output_markdown is not None:
            output_markdown.write_text(_markdown(points, threshold_pct, totals), encoding="utf-8")
        if output_junit is not None:
            output_junit.write_bytes(_junit(points, threshold_pct, totals))
    return df, tally
