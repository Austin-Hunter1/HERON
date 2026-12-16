"""
Turn the jobs of a batch file into tasks, and each task into one command line.

A `pipeline` job with more than one channel becomes one task per channel, so a
failure on one channel does not hide the result of the others.  This module has
no side effects.  It gets the experiment catalog as an argument, so the tests can
check it with no data on disk.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .config import REPO_ROOT, BatchConfig, JobSpec

RUN_NOTEBOOK_SCRIPT = Path("scripts") / "run_notebook.py"


class Catalog(Protocol):
    """What the expansion needs to know about the collects folder."""

    def experiment_index(self, experiment: str) -> int | None:
        """The `exp` index of the experiment folder `experiment`, or None when it is not there."""

    def channel_indices(self, experiment: str) -> list[int]:
        """The `ch` indices of every channel of the experiment."""


@dataclass(frozen=True)
class Task:
    """One command that the runner starts, with its own status in the state file."""

    task_id: str
    job: JobSpec
    channel: int | None = None
    depends_on: tuple[str, ...] = ()
    error: str | None = None
    """Set when the task cannot run (for example, the experiment is not found)."""
    segment: str | None = None
    """Collect id of the channel block (kind segmented)."""


SegmentLister = Callable[[JobSpec], list[str]]
"""Gives the collect ids of the channel blocks of a segmented job."""


def list_segment_blocks(job: JobSpec) -> list[str]:
    """
    The real lister: scan the source of the job with `utils.segment_join`.

    It keeps the blocks that start on `job.dates` and the channels of
    `job.bands` and `job.antennas` (all when not given).
    """
    import sys

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from utils import segment_join as sj

    assert job.source is not None
    cfg = sj.load_source(job.source)
    blocks = sj.find_blocks(cfg, sj.scan_files(cfg), set(job.dates) if job.dates else None)
    return [c.collect_id for b in blocks for c in b.channels
            if (job.bands is None or c.band in job.bands)
            and (job.antennas is None or c.antenna in job.antennas)]


def expand(cfg: BatchConfig, catalog: Catalog, segments: SegmentLister = list_segment_blocks) -> list[Task]:
    """
    Make the ordered task list of the batch.

    Why the catalog is read here: "channels: all" must become real channel
    indices before the run starts, so that each channel has its own line in the
    state file and its own log.
    """
    tasks: list[Task] = []
    ids_of_job: dict[str, list[str]] = {}
    for job in cfg.jobs:
        depends = tuple(tid for name in job.after for tid in ids_of_job[name])
        if job.kind == "segmented":
            # One task per channel block: each joins, runs and deletes on its own,
            # so only one joined file is on the disk at a time (D-119).
            try:
                collect_ids = segments(job)
            except (OSError, ValueError) as exc:
                tasks.append(Task(job.name, job, depends_on=depends, error=f"segment scan failed: {exc}"))
                ids_of_job[job.name] = [job.name]
                continue
            if not collect_ids:
                tasks.append(Task(job.name, job, depends_on=depends,
                                  error="no channel block matches source, dates, bands and antennas."))
                ids_of_job[job.name] = [job.name]
                continue
            for cid in collect_ids:
                tasks.append(Task(f"{job.name}.{cid}", job, depends_on=depends, segment=cid))
            ids_of_job[job.name] = [f"{job.name}.{cid}" for cid in collect_ids]
            continue
        if job.kind != "pipeline":
            tasks.append(Task(job.name, job, depends_on=depends))
            ids_of_job[job.name] = [job.name]
            continue
        assert job.experiment is not None
        if catalog.experiment_index(job.experiment) is None:
            tasks.append(Task(job.name, job, depends_on=depends,
                              error=f"experiment '{job.experiment}' is not in the collects folder."))
            ids_of_job[job.name] = [job.name]
            continue
        known = catalog.channel_indices(job.experiment)
        channels = list(job.channels) if job.channels is not None else known
        new = []
        for channel in channels:
            task_id = f"{job.name}.ch{channel}"
            error = None if channel in known else (
                f"channel {channel} is not in experiment '{job.experiment}' (channels: {known}).")
            tasks.append(Task(task_id, job, channel=channel, depends_on=depends, error=error))
            new.append(task_id)
        ids_of_job[job.name] = new
    return tasks


def build_command(task: Task, cfg: BatchConfig, catalog: Catalog, python: str,
                  notebooks_dir: Path) -> list[str]:
    """
    The command line of one task.  Paths are relative to the repository root,
    which is the working folder of the child process.

    Why the experiment index is read again here: `exp` indices come from the
    sorted folder names.  A new experiment folder copied in during a long batch
    can move them.  A fresh look-up just before the start keeps the right one.
    """
    job = task.job
    if job.kind == "pipeline":
        assert job.experiment is not None and task.channel is not None
        exp_index = catalog.experiment_index(job.experiment)
        if exp_index is None:
            raise LookupError(f"experiment '{job.experiment}' is not in the collects folder now.")
        cmd = [python, "-m", "pipeline_gui",
               "--experiment", str(exp_index), "--channel", str(task.channel),
               "--notebooks", ",".join(job.notebooks),
               "--cell-timeout-s", str(cfg.defaults.cell_timeout_s)]
        if cfg.collects_dir is not None:
            cmd += ["--collects", str(cfg.collects_dir)]
        if job.signals is not None:
            cmd += ["--signals", ",".join(job.signals)]
        return cmd + list(job.args)
    if job.kind == "notebook":
        assert job.notebook is not None
        cmd = [python, str(RUN_NOTEBOOK_SCRIPT), job.notebook,
               "--timeout", str(cfg.defaults.cell_timeout_s),
               "--out", str(notebooks_dir / f"{task.task_id}.ipynb")]
        for key, value in job.overrides.items():
            cmd += ["--set", f"{key}={value}"]
        if job.stop_before:
            cmd += ["--stop-before", job.stop_before]
        return cmd + list(job.args)
    if job.kind == "segmented":
        assert job.source is not None and task.segment is not None
        cmd = [python, "-m", "batch.segmented_task", "--source", job.source,
               "--collect-id", task.segment, "--notebooks", ",".join(job.notebooks),
               "--min-free-gb", str(cfg.defaults.min_free_gb),
               "--cell-timeout-s", str(cfg.defaults.cell_timeout_s)]
        if job.signals is not None:
            cmd += ["--signals", ",".join(job.signals)]
        return cmd + (["--", *job.args] if job.args else [])
    assert job.script is not None
    return [python, str(Path(job.script)), *job.args]


class CollectsCatalog:
    """
    The real catalog: `utils.catalog.list_channels` on the collects folder.

    It reads the folder again at each call, because a long batch can outlive
    the folder contents it saw at the start.
    """

    def __init__(self, collects_dir: Path):
        self.collects_dir = collects_dir

    def _channels(self):
        import sys

        # `import utils` must find this repository's utils/ (see run_notebook.py).
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from utils import catalog

        return catalog.list_channels(self.collects_dir)

    def experiment_index(self, experiment: str) -> int | None:
        return next((c.experiment_index for c in self._channels() if c.experiment_name == experiment), None)

    def channel_indices(self, experiment: str) -> list[int]:
        return sorted({c.channel_index for c in self._channels() if c.experiment_name == experiment})
