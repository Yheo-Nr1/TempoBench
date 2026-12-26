"""Portable inventory of one pipeline run. Paths are relative to the manifest."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import mkdtemp
from typing import Any

from . import __version__
from .runner.provenance import PROVENANCE_FILENAME

RAW_FILES = {"runs.jsonl", PROVENANCE_FILENAME}
REPORT_FILES = {"summary.csv", "report.html"}
COMPARISON_FILES = {"comparison.html", "comparison.csv", "comparison.json", "comparison.md", "comparison.xml"}
ARTIFACTS = RAW_FILES | REPORT_FILES | COMPARISON_FILES | {"fits.csv"}
MANIFEST = "manifest.json"


def describe_file(path: Path) -> dict[str, int | str]:
    """Hash in chunks so verifying a large trial log takes bounded memory."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return {"bytes": size, "sha256": digest.hexdigest()}


@dataclass
class PipelineResult:
    planned_trials: int
    seed: int
    workers: int
    retries: int
    strict: bool
    reused_trials: int = 0
    statuses: dict[str, int] = field(default_factory=dict)
    configurations: int = 0
    time_sources: dict[str, int] = field(default_factory=dict)
    fit_confidence: dict[str, int] = field(default_factory=dict)
    comparison: dict[str, int] | None = None
    threshold_pct: float | None = None
    baseline_sha256: str | None = None
    failures: list[str] = field(default_factory=list)
    archived_directory: str | None = None
    artifacts: dict[str, dict[str, int | str]] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return not self.failures

    def publish(self, stage: Path, destination: Path) -> None:
        """Publish only complete files and replace the manifest last."""
        for name in sorted(ARTIFACTS):
            staged = stage / name
            if name in RAW_FILES:
                self.artifacts[name] = describe_file(destination / name)
            elif staged.is_file() and (name not in COMPARISON_FILES or self.comparison is not None):
                self.artifacts[name] = describe_file(staged)
        # A previous passing JUnit or JSON file must not survive alongside
        # a failed comparison. Preserve obsolete files outside the active set.
        stale = [name for name in sorted(ARTIFACTS - self.artifacts.keys()) if (destination / name).is_file()]
        if stale:
            archive = Path(mkdtemp(prefix="previous-", dir=destination))
            self.archived_directory = archive.name
            for name in stale:
                (destination / name).replace(archive / name)
        for name in sorted(self.artifacts.keys() - RAW_FILES):
            (stage / name).replace(destination / name)
        data = {"schema_version": 1, "tembench_version": __version__, "passed": self.passed, **asdict(self)}
        manifest = stage / MANIFEST
        manifest.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        manifest.replace(destination / MANIFEST)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate key in manifest.")
    return values


def verify_manifest(path: Path) -> dict[str, Any]:
    """Check a downloaded bundle against its inventory without running any code."""
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError("Expected a TempoBench manifest with schema_version 1.")
    if type(data.get("passed")) is not bool or not isinstance(data.get("artifacts"), dict):
        raise ValueError("Manifest must include passed and artifacts.")
    if not isinstance(data.get("failures"), list) or data["passed"] == bool(data["failures"]):
        raise ValueError("The pipeline outcome and failure list disagree.")
    if data["passed"]:
        counts = data.get("statuses")
        if not isinstance(counts, dict) or any(type(n) is not int or n < 0 for n in counts.values()):
            raise ValueError("Invalid trial counts.")
        if not counts.get("ok") or sum(counts.values()) != data.get("planned_trials"):
            raise ValueError("Passing manifest has incomplete trial counts.")
        allowed = {"ok"} if data.get("strict") else {"ok", "timeout", "skipped"}
        if any(n and key not in allowed for key, n in counts.items()):
            raise ValueError("Passing manifest contains unsuccessful trials.")
    if data["passed"] and data.get("baseline_sha256") is not None and data.get("comparison") is None:
        raise ValueError("Missing comparison for the recorded baseline.")
    comparison = data.get("comparison")
    if comparison is not None:
        if not isinstance(comparison, dict) or type(comparison.get("regressions")) is not int or comparison["regressions"] < 0:
            raise ValueError("Invalid comparison tally.")
        if data["passed"] and comparison["regressions"]:
            raise ValueError("Passing manifest contains regressions.")
    files = data["artifacts"]
    required = set(RAW_FILES)
    if data["passed"] or data.get("configurations"):
        required.update(REPORT_FILES)
    if data.get("fit_confidence"):
        required.add("fits.csv")
    if data.get("comparison") is not None:
        required.update(COMPARISON_FILES)
    if missing := required.difference(files):
        raise ValueError(f"Missing artifact entries: {', '.join(sorted(missing))}")
    errors = []
    for name in sorted(ARTIFACTS - files.keys()):
        if (path.parent / name).exists() or (path.parent / name).is_symlink():
            errors.append(f"{name} is present but not listed in this manifest")
    for name, metadata in files.items():
        # Restrict names before touching the filesystem, including on Windows.
        if name not in ARTIFACTS:
            raise ValueError(f"Unexpected artifact name {name!r}.")
        artifact = path.parent / name
        if artifact.is_symlink() or not artifact.is_file():
            errors.append(f"{name} is missing or not a regular file")
        elif not isinstance(metadata, dict) or type(metadata.get("bytes")) is not int or metadata != describe_file(artifact):
            errors.append(f"{name} has a different size or SHA-256 digest")
    if errors:
        raise ValueError("\n".join(errors))
    return data
