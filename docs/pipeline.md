# Run a sweep and verify its results

Use `tembench pipeline` to take one YAML config through measurement, summary, model fitting and HTML reporting. Add a baseline to get a regression check in the same run. If you already have two summary CSVs, use [compare](ci-exports.md) directly.

## First run

Start at the repository root after [installing TempoBench](../README.md#installation). Only run configurations you trust. Builds and benchmarks execute commands on your machine.

```bash
tembench plan --config examples/quickstart.yaml --output artifacts/plan.json
tembench pipeline --config examples/quickstart.yaml --out-dir artifacts/first
tembench verify --manifest artifacts/first/manifest.json --require-passed
```

Open `artifacts/first/report.html`. The [quickstart](../examples/quickstart.yaml) sorts lists of four sizes in two input orders. Its eight warm-ups and 40 measured trials amount to 48 Python launches. The command reports its own sort time. The short run demonstrates the workflow, and its fitted curves may have low confidence.

To narrow the sweep, give [plan and pipeline the same selectors](planning.md).

```bash
tembench pipeline --config examples/quickstart.yaml --out-dir artifacts/sorted \
  --bench py_sort --where impl=sorted --where n=4000 --where n=16000
```

## Continue or regenerate

Use a separate directory for each independent sweep. The pipeline refuses to overwrite an existing output by default. Keep the two raw files together and add `--resume` to the same command after an interruption. This also works with a compatible checkpoint from `tembench run`.

```bash
tembench pipeline --config examples/quickstart.yaml --out-dir artifacts/first --resume
```

With a complete checkpoint, this command regenerates derived files without another build or trial. You can change the reporting strategy, strictness or comparison threshold. To open the HTML without network access, install `pip install -e ".[offline]"` and add `--offline` when regenerating.

The [checkpoint guide](resume.md) explains what must match. In particular, keep the same working directory, Python executable, seed, retry count, worker count and selected configuration. A run ID and fingerprint cannot detect a change to the program being benchmarked or its input data. Start fresh for those changes.

## Compare a change

Keep the baseline outside the output directory. Run this command after making the change you want to measure, on comparable hardware with the same input selection.

```bash
tembench pipeline --config examples/quickstart.yaml --out-dir artifacts/current \
  --baseline artifacts/first/summary.csv --threshold 10 --strict
```

A slowdown **greater than 10%** fails this example. The default is 5%. A measured baseline point that disappears or loses its comparable timing also fails. Tiny inputs on a shared machine can vary more than this threshold. Use realistic inputs and repeat measurements on a quiet machine before choosing a CI limit.

| Outcome | What to inspect |
| --- | --- |
| Failed command or build | The pipeline exits nonzero. `tembench inspect --runs artifacts/current/runs.jsonl` shows recent records and messages. |
| Some timeouts or skipped trials | The pipeline tolerates them when there are usable timings. `--strict` fails on either status. A lost baseline measurement still fails the comparison. |
| No usable timing | The pipeline exits nonzero and keeps the raw files and a failed manifest. |
| Regression | The pipeline writes all five comparison files and exits nonzero. |
| Setup error or interruption | A new manifest may be absent. Check the command exit code before consuming results. Resume with matching checkpoints. |

## Result files

| Output | Contents |
| --- | --- |
| `runs.jsonl`, `provenance.json` | Raw trial records and the execution environment, including any continuations |
| `summary.csv` | One row per configuration, with timings and status counts, including failed points |
| `report.html` | Overview, charts when a size axis exists, fit evidence and measured values |
| `fits.csv` | Fitted series, only when the data supports at least one fit |
| `comparison.html`, `comparison.csv`, `comparison.json`, `comparison.md`, `comparison.xml` | [Baseline results](ci-exports.md) for people, automation and JUnit readers |
| `manifest.json` | Versioned inventory, trial counts, settings, outcome and any reasons for failure |

The pipeline stages derived files in the result directory and publishes the manifest last. Use one writer per directory. Supply `--baseline` again when resuming a directory with comparison outputs. If a new comparison cannot be produced, superseded files move into a `previous-*` subdirectory. Consume only the top-level files listed in the latest manifest.

## Verify a downloaded run

```bash
tembench verify --manifest artifacts/current/manifest.json
tembench verify --manifest artifacts/current/manifest.json --require-passed
```

The first command checks the inventory and the byte count and SHA-256 digest of every listed file. It accepts a complete record of a failed benchmark. The second command also requires a passing pipeline result. Both work after moving the bundle to a different directory. Checksums detect file changes relative to the manifest. Obtain the manifest from a trusted source.

Schema version 1 records the following fields.

- `schema_version`, `tembench_version`, `passed` and `failures` identify the format, producer and overall outcome.
- `seed`, `workers`, `retries`, `strict`, `planned_trials`, `reused_trials` and `statuses` describe the execution. Status counts include resumed trials. Missing status keys mean zero.
- `configurations` counts summary rows. `time_sources` counts measured rows by source and `fit_confidence` counts fitted series by confidence.
- `baseline_sha256`, `threshold_pct` and `comparison` describe the optional baseline and the comparison totals. A null comparison means no comparison was produced.
- `artifacts` maps each top-level filename to `bytes` and `sha256`. `archived_directory` names any directory of superseded files.

Review command lines, captured output, hostnames and working paths before sharing raw results or reports. To publish just a CI summary, use the [Markdown and JUnit examples](ci-exports.md).
