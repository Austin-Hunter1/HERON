"""
Run the tasks of a batch one after the other, and keep the state file current.

The runner adds these safety functions around each command:

1. A time limit for each task.  At the limit it stops the task and all of its
   child processes (nbconvert and the Jupyter kernel).
2. A log file for each task, with the full output of each try.
3. A free-disk check before each task.  When the disk is almost full, the batch
   stops with a message; it does not fill the disk and fail every later task.
4. Retries, from the batch file.
5. A clean stop on Ctrl+C, a kill (SIGTERM), or a closed terminal (SIGHUP).  The
   running task goes back to "pending", so the next start runs it again.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import REPO_ROOT, BatchConfig
from .jobs import Catalog, Task, build_command
from .state import (
    BLOCKED,
    FAILED,
    PASSED,
    PENDING,
    RUNNING,
    BatchLock,
    BatchState,
    now_text,
    write_summary,
)


class StopRequested(Exception):
    """A person or the system asked the batch to stop."""


class LowDisk(Exception):
    """The free disk space is below `defaults.min_free_gb`."""


@dataclass(frozen=True)
class BatchPaths:
    """Where one batch keeps its files."""

    root: Path

    @property
    def state(self) -> Path:
        return self.root / "state.json"

    @property
    def lock(self) -> Path:
        return self.root / "batch.lock"

    @property
    def summary(self) -> Path:
        return self.root / "summary.md"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def notebooks(self) -> Path:
        return self.root / "notebooks"


def child_environment(cfg: BatchConfig) -> dict[str, str]:
    """
    The environment of each task.

    Why each value: `MPLBACKEND=Agg` lets matplotlib draw with no display (a
    batch keeps running after the X2Go session closes).  `PYTHONUNBUFFERED=1`
    writes each line to the log at once, so `tail -f` shows live progress.  A
    `collects_dir` from the batch file is given as `COLLECTS_PATH`; a value set
    in the shell wins over `.env` (see `utils/environment_variables.py`).
    """
    env = dict(os.environ)
    env["MPLBACKEND"] = "Agg"
    env["PYTHONUNBUFFERED"] = "1"
    if cfg.collects_dir is not None:
        env["COLLECTS_PATH"] = str(cfg.collects_dir)
    return env


def free_gb(path: Path) -> float:
    """Free space, in GB, on the disk that holds `path` (or its nearest existing parent)."""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free / 1e9


def _kill_tree(process: subprocess.Popen) -> None:
    """Stop the process and all of its children."""
    if process.poll() is not None:
        return
    if sys.platform.startswith("win"):
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                       capture_output=True, check=False)
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=30)
        except ProcessLookupError:
            return
        except subprocess.TimeoutExpired:
            # The kernel did not stop on SIGTERM.  Force it.
            os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def run_command(cmd: list[str], log_path: Path, timeout_s: float, env: dict[str, str]) -> tuple[int | None, str]:
    """
    Run one command with its output appended to `log_path`.

    Returns `(exit code, message)`.  The exit code is None when the time limit
    stopped the command.  A stop request stops the command and is raised again.
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(f"\n===== {now_text()}  start: {' '.join(cmd)}\n")
        log.flush()
        process = subprocess.Popen(
            cmd, cwd=REPO_ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            # Own process group: a kill reaches the kernel too, and a Ctrl+C in
            # the runner terminal does not reach the child before the runner
            # can record it.
            start_new_session=not sys.platform.startswith("win"),
        )
        try:
            code: int | None = process.wait(timeout=timeout_s)
            message = "" if code == 0 else f"exit code {code}"
        except subprocess.TimeoutExpired:
            _kill_tree(process)
            code, message = None, f"stopped at the time limit ({timeout_s / 3600:.2f} h)"
        except BaseException:
            _kill_tree(process)
            log.write(f"===== {now_text()}  stopped by a stop request\n")
            raise
        log.write(f"===== {now_text()}  end: {message or 'passed'}\n")
    return code, message


def remove_segment_tmp(task: Task, outputs_dir: Path | None) -> None:
    """
    Delete the temporary join folder of a segmented task (D-119).

    Why here too: the task deletes its own folder at the end.  But a forced
    kill (SIGKILL after the time limit) skips that step, and the joined file can
    be many GB.  This second delete in the runner is the backup.
    """
    if task.job.kind != "segmented" or task.segment is None or outputs_dir is None:
        return
    # segmented_task puts the repository root on sys.path before it imports utils.
    from .segmented_task import sj, tmp_dir_for

    assert task.job.source is not None
    tmp_subdir = sj.load_source(task.job.source).tmp_subdir
    shutil.rmtree(tmp_dir_for(outputs_dir, tmp_subdir, task.segment), ignore_errors=True)


def _install_stop_handlers() -> None:
    """Turn SIGTERM and SIGHUP into `StopRequested`, the same as Ctrl+C."""

    def handler(signum, _frame):
        raise StopRequested(f"signal {signum}")

    signal.signal(signal.SIGTERM, handler)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, handler)


def run_batch(cfg: BatchConfig, tasks: list[Task], catalog: Catalog, paths: BatchPaths, *,
              retry_failed: bool = False, only: set[str] | None = None,
              python: str = sys.executable, outputs_dir: Path | None = None,
              runner: Callable = run_command, say: Callable[[str], None] = print) -> int:
    """
    Run every task that has not passed.  Return 0 when all selected tasks passed.

    `only` limits the run to tasks of these job names (or task ids).  `runner` is
    `run_command`; the tests give a stand-in.
    """
    lock = BatchLock(paths.lock)
    lock.acquire()
    state = BatchState(paths.state, [t.task_id for t in tasks])
    if retry_failed:
        state.reset_failed()
    env = child_environment(cfg)
    _install_stop_handlers()
    exit_code = 0

    def save():
        state.save()
        write_summary(paths.summary, cfg.batch_name, state, paths.logs)

    try:
        save()
        for task in tasks:
            entry = state.tasks[task.task_id]
            if only and task.job.name not in only and task.task_id not in only:
                continue
            if entry.status == PASSED:
                continue
            if entry.status == FAILED:
                say(f"[skip] {task.task_id}: failed before (use --retry-failed to run it again)")
                exit_code = 1
                continue
            if task.error:
                entry.status, entry.message = FAILED, task.error
                say(f"[fail] {task.task_id}: {task.error}")
                exit_code = 1
                save()
                continue
            waiting = [d for d in task.depends_on if state.tasks[d].status != PASSED]
            if waiting:
                entry.status, entry.message = BLOCKED, f"waits for: {', '.join(waiting)}"
                say(f"[block] {task.task_id}: {entry.message}")
                exit_code = 1
                save()
                continue

            for folder in {paths.root, outputs_dir} - {None}:
                free = free_gb(folder)
                if free < cfg.defaults.min_free_gb:
                    raise LowDisk(f"only {free:.1f} GB free at {folder}; the batch needs "
                                  f"{cfg.defaults.min_free_gb} GB (defaults.min_free_gb).")

            timeout_s = task.job.timeout_s or cfg.defaults.job_timeout_s
            retries = cfg.defaults.retries if task.job.retries is None else task.job.retries
            log_path = paths.logs / f"{task.task_id}.log"
            for _attempt in range(retries + 1):
                try:
                    cmd = build_command(task, cfg, catalog, python, paths.notebooks)
                except LookupError as exc:
                    entry.status, entry.message, entry.command = FAILED, str(exc), []
                    break
                entry.status, entry.started, entry.finished = RUNNING, now_text(), None
                entry.attempts += 1
                entry.command = cmd
                entry.message = ""
                save()
                say(f"[run ] {task.task_id} (try {entry.attempts}, limit {timeout_s / 3600:.1f} h)  log: {log_path}")
                start = time.monotonic()
                try:
                    code, message = runner(cmd, log_path, timeout_s, env)
                finally:
                    remove_segment_tmp(task, outputs_dir)
                entry.duration_s = round(time.monotonic() - start, 1)
                entry.finished, entry.exit_code, entry.message = now_text(), code, message
                entry.status = PASSED if code == 0 else FAILED
                save()
                if code == 0:
                    break
            say(f"[{'pass' if entry.status == PASSED else 'fail'}] {task.task_id}"
                f"{'' if entry.status == PASSED else ': ' + entry.message}")
            if entry.status != PASSED:
                exit_code = 1
    except (StopRequested, KeyboardInterrupt) as exc:
        for entry in state.tasks.values():
            if entry.status == RUNNING:
                entry.status, entry.message = PENDING, "stopped by a stop request; runs again"
        say(f"Batch stopped ({exc or 'Ctrl+C'}). Start it again to continue.")
        exit_code = 130
    except LowDisk as exc:
        say(f"Batch stopped: {exc}")
        exit_code = 3
    finally:
        save()
        lock.release()
    counts = state.counts()
    say("Totals: " + ", ".join(f"{k} {v}" for k, v in counts.items() if v) + f".  Summary: {paths.summary}")
    if exit_code == 0 and counts[PENDING] + counts[BLOCKED] + counts[FAILED] and not only:
        exit_code = 1
    return exit_code
