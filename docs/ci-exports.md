# Compare benchmarks in CI

Keep a summary from a known-good run as your baseline. Use the same input grid,
timing method and machine class for the new run. The shared grid columns must
identify one row per configuration in both CSV files.

```bash
tembench compare \
  --current artifacts/summary.csv \
  --baseline baseline/summary.csv \
  --threshold 5 \
  --output artifacts/comparison.html \
  --output-csv artifacts/comparison.csv \
  --output-json artifacts/comparison.json \
  --output-markdown artifacts/comparison.md \
  --output-junit artifacts/comparison.xml
```

The HTML report is always produced for a valid comparison. Choose any combination
of the other four outputs. Give each a separate path. Use `--offline` to
[embed the chart renderer](../README.md#offline-reports) in the HTML.

**A regression writes all requested files and exits with status 1.** A passing
comparison exits with status 0. Invalid input, including a baseline without
timings, also fails. Use a fresh artifact directory for each job so a failed
comparison cannot leave an older report looking current.

## GitHub Actions

After creating the current summary and fetching the baseline, add these steps.
The second step runs even if the comparison finds regressions.

```yaml
- name: Compare timings
  run: |
    tembench compare \
      --current artifacts/summary.csv --baseline baseline/summary.csv \
      --output-markdown artifacts/comparison.md \
      --output-json artifacts/comparison.json \
      --output-junit artifacts/comparison.xml

- name: Add results to the job summary
  if: always()
  run: |
    if [ -f artifacts/comparison.md ]; then
      cat artifacts/comparison.md >> "$GITHUB_STEP_SUMMARY"
    fi
```

The Markdown summary lists up to ten changes. It shows configurations that
could not be checked first, followed by slowdowns and then improvements.
Within each group, larger percentage changes appear first. It escapes grid
labels and shortens long ones for display.

JUnit XML contains one test case per configuration. A slowdown above the
threshold, a missing timing or an incompatible timing source produces a
failure with the reason. Configurations without a baseline timing are skipped.
Use the CSV for the full set of shared metrics, including memory.

## JSON schema version 1

The JSON contains one point per configuration, including those omitted from
the Markdown summary. For example, a 12% slowdown with a 5% threshold produces
the following result.

```json
{
  "schema_version": 1,
  "threshold_pct": 5.0,
  "passed": false,
  "totals": {
    "compared": 1,
    "regressions": 1,
    "improvements": 0,
    "unmeasured": 0,
    "points": 1,
    "skipped": 0
  },
  "points": [
    {
      "keys": {"bench": "sort", "n": 1000},
      "metric": "time_ms_median",
      "verdict": "slower",
      "regression": true,
      "current_ms": 112.0,
      "baseline_ms": 100.0,
      "delta_ms": 12.0,
      "delta_pct": 12.0
    }
  ]
}
```

| Verdict | Counts toward | JUnit result |
|---|---|---|
| `slower` | `compared`, `regressions` | Failed |
| `faster` | `compared`, `improvements` | Passed |
| `unchanged` | `compared` | Passed |
| `missing in current`, `no successful trial`, `timing source changed` | `unmeasured`, `regressions` | Failed |
| `new`, `unmeasured` | `skipped` | Skipped |

The total number of points equals `compared + unmeasured + skipped`.
The **count** `totals.unmeasured` covers points the baseline measured that
could no longer be checked. The **verdict** `unmeasured` means neither run
measured the point.

- `keys` holds the shared grid values. Use these to identify a configuration
  across runs, since array order may change.
- `metric` names the duration column used for that point. If one side
  self-reports and the other measures wall time, both use wall time when
  available. Otherwise the metric and both changes are `null`.
- `delta_ms` is current minus baseline. A positive change means slower.
  Missing measurements and undefined changes are `null`. A zero baseline
  leaves `delta_pct` undefined. Any increase from zero counts as slower.
- `passed` and each point's `regression` use the same threshold as the CLI.
  A change exactly at the threshold is unchanged.
