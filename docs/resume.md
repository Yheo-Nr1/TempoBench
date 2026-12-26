# Resuming interrupted sweeps

Run the same command again with `--resume`. You can include the flag from the first run, which makes the command suitable for a restartable job.

```bash
tembench run --config examples/quickstart.yaml --out-dir artifacts --resume
```

Keep `runs.jsonl` and `provenance.json` together. If both files are absent, TempoBench starts a fresh sweep. If every repetition is already recorded, it leaves both files untouched, runs no builds or benchmarks, and reports the saved results. The `pipeline` command also accepts `--resume` and can regenerate reports from a completed sweep.

To continue a subset, repeat the same selection and execution options.

```bash
tembench run --config examples/quickstart.yaml --out-dir random-sort \
  --bench py_sort --where impl=random --seed 19 -j 2 --resume
```

## What gets repeated

- Every saved repetition counts, including failed, errored, timed-out and skipped trials. Exit status uses the entire sweep, so finishing the remaining work cannot hide a prior failure. The usual `run` flags `--strict` and `--allow-failures` apply.
- A benchmark builds once if it still has work to execute. Each unfinished point runs its configured warm-ups again before measuring the missing repetitions. A failed build produces error records only for those missing repetitions.
- Timeout pruning carries over. Serial runs remember which sizes timed out within each series. Parallel runs skip only the remaining repetitions of the timed-out point.
- The serial runner flushes each final record. Parallel workers return a point's results as a batch. A command that ran without a saved result may run again, so use benchmarks that can safely repeat. Run one writer per output directory.

## How matching works

The provenance snapshot records a run ID and a fingerprint of the effective configuration, grid order, seed, retry budget, working directory and Python executable. The fingerprint covers configured environment values without copying them into the snapshot. Changes to program files, input data, inherited environment values and hardware are outside this check. Use a fresh directory if those change.

Each new JSONL record includes `run_id`, a zero-based `point_index` in the seeded grid, and a one-based `rep`. This distinguishes repeated parameter values and lets concurrent points finish in any order. Additional invocations appear under `resumes` in the original provenance snapshot.

## If validation fails

TempoBench checks the saved records before writing or launching any command. A missing file, incompatible config, damaged record, duplicate repetition, or gap within a point stops recovery. A complete final record without a newline is valid. For a damaged file, preserve a copy of the directory and restore a matching checkpoint or start in a fresh directory. Older runs without a fingerprint remain usable for summaries and reports.

`--append` starts another full sweep in the same file. It cannot be combined with `--resume`, and appended logs cannot be resumed. A plain `run` without either flag overwrites the existing raw results.
