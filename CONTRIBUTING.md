# Contributing to TempoBench

Browse the [good first issues](https://github.com/djeada/TempoBench/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22) for small tasks with a starting file, acceptance criteria and a focused test command. Check the issue for existing work before starting.

## Run locally

Use Python 3.10 or later. Run the following in a fresh virtual environment from the repository root.

```bash
python -m pip install -e ".[dev]"
tembench plan --config examples/quickstart.yaml
tembench pipeline --config examples/quickstart.yaml --out-dir artifacts/local
python -m pytest -q tests/test_pipeline.py
```

The [pipeline guide](docs/pipeline.md) explains how to rerun or resume the example. Choose a new directory when measuring changes to the benchmark itself.

## Find the relevant code

| Task | Start with | Focused tests |
| --- | --- | --- |
| CLI options, help and errors | `cli/commands/` and `cli/app.py` | `tests/test_cli.py` |
| YAML or command expansion | `config.py`, `placeholders.py`, `planning.py` | `tests/test_config.py`, `tests/test_plan.py` |
| Trial execution and recovery | `runner/` | `tests/test_runner.py`, `tests/test_resume.py` |
| Summary and comparison | `summarize.py`, `reporting/comparison.py` | `tests/test_summarize.py`, `tests/test_comparison.py` |
| Charts and HTML | `plotting/`, `reporting/assets/` | `tests/test_plotting.py`, `tests/test_report_html.py` |

Python module paths in the table are relative to `src/tembench/`. For a CLI change, use Typer's `CliRunner` and pytest's `tmp_path` fixture. For timing comparisons, use fixed input records or a command that emits a known `TEMPOBENCH_MS` value. Avoid assertions about how fast the CI machine should run.

## Before opening a pull request

```bash
ruff check src tests
mypy src tests
python -m pytest -q
```

The optional integration checks use FFmpeg for video and `g++` and `rustc` for the cross-language examples. Use `pytest -rs` to see skipped checks.

Describe the behavior you changed, link the related issue and include the commands you tested. For a visual change, show the result in light and dark mode. Leave generated runs and reports out of the commit.
