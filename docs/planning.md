# Plan a benchmark sweep

Use `tembench plan` to see which commands a sweep will run and how many processes it could launch. Planning loads and validates the YAML, expands command templates and checks CPU affinity on this machine. It never runs a build or a benchmark. Use `tembench validate` when you also want to try the smallest input.

## Try a smaller sweep

From the repository root, preview two input sizes and two implementations in the [unique-count example](../examples/unique_bench.yaml).

```bash
tembench plan --config examples/unique_bench.yaml \
  --where n=2000 --where n=5000 \
  --where impl=hash_set --where impl=sort_scan \
  --retries 1
```

This selection has four grid points. With the example's five repeats and one warm-up per point, a successful run launches 24 processes. A single retry per failed trial allows up to 20 extra launches. The ten-second timeout therefore gives a **440-second aggregate timeout budget**.

Run the same selection by changing the subcommand and choosing an output directory.

```bash
tembench run --config examples/unique_bench.yaml \
  --where n=2000 --where n=5000 \
  --where impl=hash_set --where impl=sort_scan \
  --retries 1 --out-dir artifacts/small
```

## Select benchmarks and inputs

`plan`, `run` and `pipeline` use the same selectors. You can apply both kinds in one command.

```bash
tembench plan --config examples/cross_language/merge_sort/benchmark.yaml \
  --bench cpp --bench python --where n=1000
```

- Repeat `--bench NAME` to include multiple benchmarks. Omitting it selects every benchmark.
- Repeat `--where KEY=VALUE` for several values of one axis. A point must match one selected value on **each** filtered axis. Unfiltered axes keep every value.
- Names and values match exactly, including case. Use shell quotes for spaces, such as `--where 'mode=two words'`. The first equals sign separates the key from the value.
- Values are matched by their text after YAML parsing. A numeric `2` and a string `"2"` both match `--where n=2`. A string `"02"` matches `--where n=02`. Each retained value keeps its original type for command formatting.
- Selection preserves YAML order and any duplicates already in the grid. Repeating an option adds no duplicate work. Unknown names, keys or values fail before any build or trial starts.

## Read the preview and budget

The preview shows one expanded command per benchmark and grid point, up to five by default. Use `--preview 0` for counts only or `--preview N` to show up to 1,000 commands. The preview always follows configuration order, with the last grid axis varying fastest. An empty grid gives one point per benchmark.

With `limits.shuffle: true`, the runner shuffles points using `--seed` (default 42). Changing the seed updates the recorded plan settings while keeping the preview stable. Parallel results may finish in a different order. The preview limit controls how many commands are displayed. Configuration validation still checks all relevant placeholder combinations.

The budget covers all warm-ups and measured attempts across workers. Only measured trials can retry. TempoBench counts each configured build separately. Actual elapsed time depends on concurrency, command durations, build time, startup and cleanup. Pruning and failed builds can reduce the launch count. Planning counts a fresh sweep and reads no previous results.

## Save a plan or use it in CI

```bash
tembench plan --config examples/sort_bench.yaml --output artifacts/plan.json
tembench plan --config examples/sort_bench.yaml --json --preview 0
```

`--output FILE` creates the parent directory and writes JSON. `--json` or `--output -` prints JSON to standard output. Combining `--json` and `--output FILE` does both. Warnings are part of the JSON document. Check the command's exit status before using the output.

| JSON field | Meaning |
| --- | --- |
| `benchmarks`, `axis_sizes`, `grid_points` | Selected names, retained value counts and combinations per benchmark |
| `benchmark_points`, `builds` | Total benchmark and input pairs, and selected build steps |
| `limits`, `pin_cpu`, `seed`, `retries_per_trial` | Configured settings including command-line overrides |
| `trials`, `warmups` | Planned measured repetitions and discarded launches |
| `max_retries`, `max_launches` | Maximum additional attempts and total launches, excluding builds |
| `timeout_budget_sec` | Maximum launches multiplied by the per-launch timeout, or `null` if unset |
| `preview`, `preview_order`, `omitted_commands` | Sample entries with `bench`, `params` and `cmd`, their order, and the number omitted |
| `warnings` | CPU pinning and parallel pruning caveats |

The plan omits environment variables and build scripts. Command arguments and grid values appear in previews. Keep secrets out of those fields when sharing plans.
