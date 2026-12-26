"""`tembench compare` — detect regressions vs a baseline summary."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
from rich.markup import escape
from rich.panel import Panel

from ...reporting.comparison import SOURCE_CHANGED, comparison_keys
from ...reporting.exports import write_comparison_outputs
from ..app import (
    OFFLINE_OPTION,
    app,
    console,
    fail,
    output_option,
    print_artifact,
    print_heading,
)


@app.command()
def compare(
    current: Path = typer.Option(
        ..., exists=True, dir_okay=False, help="Path to current summary CSV"
    ),
    baseline: Path = typer.Option(
        ..., exists=True, dir_okay=False, help="Path to baseline summary CSV"
    ),
    threshold: float = typer.Option(5.0, help="Regression threshold as a non-negative percentage"),
    output: Path = output_option("artifacts/comparison.html", "comparison report"),
    output_csv: Optional[Path] = typer.Option(
        None, help="Optional path to save comparison CSV"
    ),
    output_json: Optional[Path] = typer.Option(None, help="Write a versioned JSON summary and every verdict"),
    output_markdown: Optional[Path] = typer.Option(None, help="Write a short Markdown summary for CI"),
    output_junit: Optional[Path] = typer.Option(None, help="Write JUnit XML with one test case per configuration"),
    offline: bool = OFFLINE_OPTION,
):
    """Compare current benchmark results against a baseline to detect regressions.

    [bold]Example:[/bold]
        tembench compare --current artifacts/summary.csv --baseline baseline/summary.csv

    Shared grid columns must uniquely identify each configuration. A configuration
    fails when it is slower than the baseline by more than the threshold percentage,
    or when the baseline measured it and the current run has no comparable timing.
    """
    print_heading(
        "Comparing Benchmark Results",
        current=current,
        baseline=baseline,
        threshold=f"{threshold:g}%",
    )

    try:
        comparison_df, tally = write_comparison_outputs(
            current, baseline, output=output, threshold_pct=threshold,
            output_csv=output_csv, output_json=output_json, output_markdown=output_markdown,
            output_junit=output_junit, offline=offline,
        )
    except (ValueError, OSError) as exc:
        raise fail(f"Cannot compare summaries: {exc}") from None
    unmeasured = tally["unmeasured"]
    slower = tally["regressions"] - unmeasured
    console.print(
        f"[dim]Compared[/dim] {tally['compared']} configuration(s)  "
        f"[dim]Faster[/dim] {tally['improvements']}  "
        f"[dim]Slower[/dim] {slower}  "
        f"[dim]Could not be checked[/dim] {unmeasured}"
    )
    if unmeasured:
        keys = comparison_keys(comparison_df)
        console.print(
            f"[red]✗[/red] {unmeasured} configuration(s) the baseline measured "
            "could not be checked (each one fails the comparison):"
        )
        for _, row in comparison_df[comparison_df["problem"] != ""].head(10).iterrows():
            point = ", ".join(f"{k}={row[k]}" for k in keys)
            console.print(f"    {escape(point)}  [dim]{row['problem']}[/dim]")

    console.print()
    print_artifact("Comparison report", output)
    for kind, path in (("CSV", output_csv), ("JSON", output_json), ("Markdown", output_markdown), ("JUnit XML", output_junit)):
        if path is not None:
            print_artifact(f"Comparison {kind}", path)

    console.print()
    if tally["regressions"] > 0:
        reasons = []
        if slower:
            reasons.append(f"{slower} slower than the baseline by more than {threshold:g}%")
        switched = int((comparison_df["problem"] == SOURCE_CHANGED).sum())
        if unmeasured > switched:
            reasons.append(f"{unmeasured - switched} measured by the baseline but missing now")
        if switched:
            reasons.append(f"{switched} with a timing source change and no comparable wall time")
        console.print(
            Panel(
                f"[red bold]⚠ {tally['regressions']} regression(s) detected[/red bold]\n\n"
                + " + ".join(reasons)
                + ".\nReview the comparison report for details.",
                title="Regression Alert",
                border_style="red",
            )
        )
        raise typer.Exit(1)
    console.print(
        Panel(
            "[green bold]✓ No regressions detected[/green bold]\n\n"
            f"No compared configuration slowed down by more than {threshold:g}%.",
            title="Comparison Passed",
            border_style="green",
        )
    )
