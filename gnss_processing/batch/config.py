"""
Load and check a batch file (YAML).

All tunable values of a batch (time limits, retries, free disk space, folders)
are in the batch file, not in the code.  The loader checks every value and stops
with a message that names the bad key.  It does not guess a value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
JOB_KINDS = ("pipeline", "notebook", "script", "segmented")
PIPELINE_NOTEBOOKS = ("00", "01", "02")
NOTEBOOK_IDS = ("00", "01", "02", "03")
# A job name becomes part of a file name.  Keep it to safe characters.
_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
# A --set key is a Python variable name in a notebook config cell.
_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class BatchConfigError(ValueError):
    """A value in the batch file is missing or not valid."""


@dataclass(frozen=True)
class Defaults:
    """Values that each job uses when the job does not give its own value."""

    job_timeout_s: float
    cell_timeout_s: int
    retries: int
    min_free_gb: float


@dataclass(frozen=True)
class JobSpec:
    """
    One job as the batch file gives it, before the runner expands it.

    Only the fields of its `kind` are used:
    - pipeline: `experiment`, `channels`, `notebooks`, `signals`, `args`
    - notebook: `notebook`, `overrides`, `stop_before`
    - script:   `script`, `args`
    - segmented: `source`, `dates`, `bands`, `antennas`, `notebooks`, `signals`, `args`
      (one-minute segment recordings, joined per block for the run; D-119)
    """

    name: str
    kind: str
    after: tuple[str, ...] = ()
    timeout_s: float | None = None
    retries: int | None = None
    experiment: str | None = None
    channels: tuple[int, ...] | None = None
    """None means every channel of the experiment."""
    notebooks: tuple[str, ...] = PIPELINE_NOTEBOOKS
    signals: tuple[str, ...] | None = None
    notebook: str | None = None
    overrides: dict[str, str] = field(default_factory=dict)
    stop_before: str | None = None
    script: str | None = None
    args: tuple[str, ...] = ()
    source: str | None = None
    """Name of a source in configs/segment_sources.yml (kind segmented)."""
    dates: tuple[str, ...] | None = None
    bands: tuple[str, ...] | None = None
    antennas: tuple[str, ...] | None = None


@dataclass(frozen=True)
class BatchConfig:
    """All settings of one batch.  See `configs/batches/example.yml`."""

    path: Path
    batch_name: str
    state_dir: Path | None
    """None: `<OUTPUTS_PATH>/batches/<batch_name>`."""
    collects_dir: Path | None
    """None: `COLLECTS_PATH` from `.env`."""
    defaults: Defaults
    jobs: tuple[JobSpec, ...]


def _require(data: Any, key: str, where: str) -> Any:
    """Return `data[key]`, or stop with the full name of the missing key."""
    if not isinstance(data, dict) or key not in data:
        raise BatchConfigError(f"missing key '{where}{key}' in the batch file.")
    return data[key]


def _number(value: Any, key: str, *, minimum: float = 0.0, integer: bool = False) -> float:
    """Check that `value` is a number not below `minimum` (bool is not a number here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BatchConfigError(f"'{key}' must be a number, got {value!r}.")
    if integer and not isinstance(value, int):
        raise BatchConfigError(f"'{key}' must be a whole number, got {value!r}.")
    if value < minimum:
        raise BatchConfigError(f"'{key}' must be {minimum} or more, got {value!r}.")
    return value


def _string_list(value: Any, key: str) -> tuple[str, ...]:
    """Check that `value` is a list of non-empty strings."""
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise BatchConfigError(f"'{key}' must be a list of text values, got {value!r}.")
    return tuple(v.strip() for v in value)


def _optional_dir(value: Any, key: str, base: Path) -> Path | None:
    """A folder path, relative to the batch file folder; None stays None."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise BatchConfigError(f"'{key}' must be a folder path or null, got {value!r}.")
    path = Path(value).expanduser()
    return path if path.is_absolute() else (base / path).resolve()


def _parse_defaults(data: Any) -> Defaults:
    """Read the `defaults` table."""
    where = "defaults."
    return Defaults(
        job_timeout_s=_number(_require(data, "job_timeout_s", where), where + "job_timeout_s", minimum=1),
        cell_timeout_s=int(_number(_require(data, "cell_timeout_s", where), where + "cell_timeout_s",
                                   minimum=1, integer=True)),
        retries=int(_number(_require(data, "retries", where), where + "retries", integer=True)),
        min_free_gb=_number(_require(data, "min_free_gb", where), where + "min_free_gb"),
    )


def _parse_job(data: Any, index: int) -> JobSpec:
    """Read one entry of the `jobs` list and check the fields of its kind."""
    where = f"jobs[{index}]."
    name = _require(data, "name", where)
    if not isinstance(name, str) or not _NAME_PATTERN.match(name):
        raise BatchConfigError(f"'{where}name' must use only letters, digits, '_', '.', '-', got {name!r}.")
    where = f"jobs[{index}] ({name})."
    kind = _require(data, "kind", where)
    if kind not in JOB_KINDS:
        raise BatchConfigError(f"'{where}kind' must be one of {JOB_KINDS}, got {kind!r}.")

    common: dict[str, Any] = {"name": name, "kind": kind}
    if data.get("after") is not None:
        common["after"] = _string_list(data["after"], where + "after")
    if data.get("timeout_s") is not None:
        common["timeout_s"] = _number(data["timeout_s"], where + "timeout_s", minimum=1)
    if data.get("retries") is not None:
        common["retries"] = int(_number(data["retries"], where + "retries", integer=True))
    if data.get("args") is not None:
        if not isinstance(data["args"], list):
            raise BatchConfigError(f"'{where}args' must be a list, got {data['args']!r}.")
        common["args"] = tuple(str(a) for a in data["args"])

    allowed = {"name", "kind", "after", "timeout_s", "retries", "args"}
    if kind == "pipeline":
        allowed |= {"experiment", "channels", "notebooks", "signals"}
        experiment = _require(data, "experiment", where)
        if not isinstance(experiment, str) or not experiment.strip():
            raise BatchConfigError(f"'{where}experiment' must be the experiment folder name, got {experiment!r}.")
        common["experiment"] = experiment.strip()
        channels = data.get("channels", "all")
        if channels != "all":
            if (not isinstance(channels, list) or not channels
                    or not all(isinstance(c, int) and not isinstance(c, bool) and c >= 0 for c in channels)):
                raise BatchConfigError(f"'{where}channels' must be 'all' or a list of channel indices, got {channels!r}.")
            common["channels"] = tuple(channels)
        if data.get("notebooks") is not None:
            notebooks = tuple(str(n) for n in data["notebooks"]) if isinstance(data["notebooks"], list) else ()
            if not notebooks or any(n not in PIPELINE_NOTEBOOKS for n in notebooks):
                raise BatchConfigError(f"'{where}notebooks' must be a list from {PIPELINE_NOTEBOOKS}, "
                                       f"got {data['notebooks']!r}. Use kind 'notebook' for notebook 03.")
            common["notebooks"] = notebooks
        if data.get("signals") is not None:
            common["signals"] = _string_list(data["signals"], where + "signals")
    elif kind == "notebook":
        allowed |= {"notebook", "set", "stop_before"}
        notebook = str(_require(data, "notebook", where))
        if notebook not in NOTEBOOK_IDS:
            raise BatchConfigError(f"'{where}notebook' must be one of {NOTEBOOK_IDS}, got {notebook!r}.")
        common["notebook"] = notebook
        overrides = data.get("set") or {}
        if not isinstance(overrides, dict):
            raise BatchConfigError(f"'{where}set' must be a table of NAME: python-source, got {overrides!r}.")
        for key in overrides:
            if not isinstance(key, str) or not _KEY_PATTERN.match(key):
                raise BatchConfigError(f"'{where}set' has a bad variable name {key!r}.")
        common["overrides"] = {k: str(v) for k, v in overrides.items()}
        if data.get("stop_before") is not None:
            common["stop_before"] = str(data["stop_before"])
    elif kind == "segmented":
        allowed |= {"source", "dates", "bands", "antennas", "notebooks", "signals"}
        source = _require(data, "source", where)
        if not isinstance(source, str) or not source.strip():
            raise BatchConfigError(f"'{where}source' must be a source name of configs/segment_sources.yml.")
        common["source"] = source.strip()
        for key in ("dates", "bands", "antennas", "signals"):
            if data.get(key) is not None:
                common[key] = _string_list([str(v) for v in data[key]] if isinstance(data[key], list)
                                           else data[key], where + key)
        for date in common.get("dates", ()):
            if not re.fullmatch(r"[0-9]{8}", date):
                raise BatchConfigError(f"'{where}dates' values must be YYYYMMDD, got {date!r}.")
        if data.get("notebooks") is not None:
            notebooks = tuple(str(n) for n in data["notebooks"]) if isinstance(data["notebooks"], list) else ()
            if not notebooks or any(n not in PIPELINE_NOTEBOOKS for n in notebooks):
                raise BatchConfigError(f"'{where}notebooks' must be a list from {PIPELINE_NOTEBOOKS}, "
                                       f"got {data['notebooks']!r}.")
            common["notebooks"] = notebooks
    else:
        allowed |= {"script"}
        script = _require(data, "script", where)
        if not isinstance(script, str) or not (REPO_ROOT / script).is_file():
            raise BatchConfigError(f"'{where}script' must be a file path relative to {REPO_ROOT}, got {script!r}.")
        common["script"] = script

    unknown = set(data) - allowed
    if unknown:
        # An unknown key is often a typing error.  Stop, so the job does not
        # run with a value the user did not intend.
        raise BatchConfigError(f"'{where}' has keys that kind '{kind}' does not use: {sorted(unknown)}.")
    return JobSpec(**common)


def load_batch(path: Path) -> BatchConfig:
    """Read and check the batch file at `path`."""
    path = Path(path).resolve()
    if not path.is_file():
        raise BatchConfigError(f"batch file not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise BatchConfigError(f"the batch file is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise BatchConfigError("the batch file must be a YAML table.")

    batch_name = _require(data, "batch_name", "")
    if not isinstance(batch_name, str) or not _NAME_PATTERN.match(batch_name):
        raise BatchConfigError(f"'batch_name' must use only letters, digits, '_', '.', '-', got {batch_name!r}.")
    jobs_data = _require(data, "jobs", "")
    if not isinstance(jobs_data, list) or not jobs_data:
        raise BatchConfigError("'jobs' must be a list with one or more jobs.")
    jobs = tuple(_parse_job(job, i) for i, job in enumerate(jobs_data))

    names = [job.name for job in jobs]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise BatchConfigError(f"job names must be unique; repeated: {duplicates}.")
    for position, job in enumerate(jobs):
        for dependency in job.after:
            # A job can wait only for a job above it.  This keeps the order of
            # the file the order of the run, and it makes a loop impossible.
            if dependency not in names[:position]:
                raise BatchConfigError(
                    f"job '{job.name}': 'after' names '{dependency}', which is not a job above it.")

    return BatchConfig(
        path=path,
        batch_name=batch_name,
        state_dir=_optional_dir(data.get("state_dir"), "state_dir", path.parent),
        collects_dir=_optional_dir(data.get("collects_dir"), "collects_dir", path.parent),
        defaults=_parse_defaults(_require(data, "defaults", "")),
        jobs=jobs,
    )
