from __future__ import annotations

from pathlib import Path

import altair as alt
import pandas as pd

from ..summarize import TIME_COL, TIME_SOURCE_COL, trial_frame, with_canonical_time
from ._common import (
    axis_scale,
    label,
    message_chart,
    multi_bench,
    number_axis,
    shared_color_scale,
    wants_log,
    with_series_label,
)


def plot_boxplot(
    runs_jsonl: Path,
    x: str | None = "impl",
    y: str | None = None,
    size: str | None = "n",
    bench: str | None = None,
    log_y: bool | None = None,
) -> alt.TopLevelMixin:
    """Create a boxplot of trial durations from raw JSONL runs.

    One box per grid point: trials are grouped by `size` (the input-size axis)
    and coloured by `x`, because pooling every input size into one box shows
    the spread of the sizes, not of the measurement.  With several benchmarks
    each gets its own row.

    With `y` unset the duration is chosen per grid point the same way
    `summarize` chooses it — self-reported when every successful trial of that
    point supplied one, otherwise wall clock — so the spread shown here is the
    spread of the numbers that were actually fitted.

    With `x` unset, each benchmark is a series.  `log_y`
    left as None picks a log axis when the durations span more than
    `LOG_SPAN`.
    """
    df, keys = trial_frame(runs_jsonl, successes_only=True, bench=bench, extra_metric=y)
    title = "Spread of trial durations"
    if df.empty:
        return message_chart("No successful trials to show", title)

    if y is None:
        df = with_canonical_time(df, keys)
        sources = df[TIME_SOURCE_COL].unique()
        y = f"{sources[0]}_ms" if len(sources) == 1 else TIME_COL

    if x is None:
        x = "bench" if "bench" in df else "_series"
        if x not in df:
            df[x] = "all"
    if x not in df or y not in df:
        return message_chart(f"The runs have no '{x}' or '{y}' field to plot", title)

    # Keep one box for every grid point, even when several other axes
    # (e.g. implementation and data type) vary at the same input size.
    facet = multi_bench(df) and x != "bench"
    by_size = size is not None and size in df.columns and size != x
    fields = list(dict.fromkeys([*keys, x, y]))
    values = pd.to_numeric(df[y], errors="coerce")
    df = df.loc[values.notna() & (values.abs() < float("inf")), fields].copy()
    df[y] = values.loc[df.index]
    if log_y is None:
        log_y = wants_log(df[y])
    elif log_y:
        df = df[df[y] > 0]
    if df.empty:
        return message_chart("No usable trial durations on this scale", title)
    axes, series, series_title = with_series_label(df.drop(columns=y), size or "", x)
    assert series is not None
    axes[y] = df[y]
    df = axes
    color = alt.Color(
        f"{series}:N", title=series_title, scale=shared_color_scale(df, series) or alt.Undefined
    )
    y_enc = alt.Y(f"{y}:Q", title=label(y), scale=axis_scale(log_y), axis=number_axis(log_y, df[y]))
    # Selections are not supported on boxplots; a legend toggle here makes
    # Vega fail with an unknown signal, so the box is left non-interactive.
    box = alt.Chart(df).mark_boxplot(
        extent="min-max",
        size=12 if by_size else 36,
        median={"color": "white", "strokeWidth": 2},
        ticks=False,
    )
    if by_size:
        chart = box.encode(
            x=alt.X(f"{size}:O", title=label(size), axis=alt.Axis(labelAngle=0)),
            xOffset=alt.XOffset(f"{series}:N"),
            y=y_enc,
            color=color,
        )
    else:
        chart = box.encode(
            x=alt.X(f"{series}:O", title=series_title, axis=alt.Axis(labelAngle=0)),
            y=y_enc,
            color=color,
        )
    chart = chart.properties(width=640, height=320)
    if facet:
        return (
            chart.facet(
                row=alt.Row(
                    "bench:N",
                    title=None,
                    header=alt.Header(labelAngle=0, labelOrient="top", labelAnchor="start"),
                )
            )
            .resolve_scale(y="independent")
            .properties(title=title)
        )
    return chart.properties(title=title)
