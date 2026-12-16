"""
The state file of a batch: the status of each task, kept on disk after each change.

Why a file: a batch can run for days.  The computer can restart, the X2Go session
can close, or a person can stop the batch.  The next start reads this file and
runs only the tasks that did not pass.
"""

from __future__ import annotations

import json
import os
import socket
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

PENDING = "pending"
RUNNING = "running"
PASSED = "passed"
FAILED = "failed"
BLOCKED = "blocked"
"""A task that waits for a task that failed.  It runs again when that task passes."""
STATUSES = (PENDING, RUNNING, PASSED, FAILED, BLOCKED)


def now_text() -> str:
    """The time now, UTC, as ISO text, for the state file and the logs."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class TaskState:
    """What the state file keeps about one task."""

    status: str = PENDING
    attempts: int = 0
    exit_code: int | None = None
    started: str | None = None
    finished: str | None = None
    duration_s: float | None = None
    message: str = ""
    command: list[str] = field(default_factory=list)


class BatchState:
    """Read, change and save the state file.  Each save replaces the file in one step."""

    def __init__(self, path: Path, task_ids: list[str], *, recover: bool = True):
        """
        `recover=True` is for a runner that starts: a task marked "running" was
        stopped by a crash, a restart or a kill, so it becomes pending.
        `recover=False` is for `python -m batch status`: it only reads, and a
        task can be running now in another process.
        """
        self.path = path
        self.tasks: dict[str, TaskState] = {}
        old = {}
        if path.is_file():
            old = json.loads(path.read_text(encoding="utf-8")).get("tasks", {})
        for task_id in task_ids:
            entry = old.get(task_id)
            self.tasks[task_id] = TaskState(**entry) if entry else TaskState()
        for entry in self.tasks.values():
            if recover and entry.status == RUNNING:
                entry.status = PENDING
                entry.message = "interrupted; runs again"

    def reset_failed(self) -> None:
        """Make the failed and blocked tasks pending again (`--retry-failed`)."""
        for entry in self.tasks.values():
            if entry.status in (FAILED, BLOCKED):
                entry.status = PENDING
                entry.attempts = 0

    def save(self) -> None:
        """Write the file through a temporary file, so a crash never leaves half a file."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"saved": now_text(), "host": socket.gethostname(),
                "tasks": {tid: asdict(t) for tid, t in self.tasks.items()}}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def counts(self) -> dict[str, int]:
        """How many tasks have each status."""
        return {s: sum(1 for t in self.tasks.values() if t.status == s) for s in STATUSES}


def write_summary(path: Path, batch_name: str, state: BatchState, logs_dir: Path) -> None:
    """
    Write a short Markdown table of all tasks.

    Why: a person who opens the lab computer after a weekend reads one file to
    see what passed, what failed, and which log to read.
    """
    counts = state.counts()
    lines = [f"# Batch {batch_name}", "", f"Updated {now_text()} on {socket.gethostname()}.", "",
             " | ".join(f"{s}: {n}" for s, n in counts.items()), "",
             "| Task | Status | Tries | Time (min) | Exit | Note | Log |",
             "|---|---|---|---|---|---|---|"]
    for task_id, t in state.tasks.items():
        minutes = "" if t.duration_s is None else f"{t.duration_s / 60:.1f}"
        exit_code = "" if t.exit_code is None else str(t.exit_code)
        note = t.message.replace("|", "/")[:120]
        lines.append(f"| {task_id} | {t.status} | {t.attempts} | {minutes} | {exit_code} | {note} | "
                     f"{logs_dir.name}/{task_id}.log |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class BatchLock:
    """
    A lock file, so that two runners never work on the same batch at once.

    A lock from a process that no longer runs on this host is old.  The new
    runner takes it.  A lock from another host is never taken: stop with a message.
    """

    def __init__(self, path: Path):
        self.path = path

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_file():
            try:
                info = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                info = {}
            host, pid = info.get("host"), info.get("pid")
            if host != socket.gethostname():
                raise RuntimeError(f"the batch is locked by host {host!r} ({self.path}). "
                                   "Stop that runner, or remove the lock file if it is old.")
            if isinstance(pid, int) and _process_alive(pid):
                raise RuntimeError(f"another runner (PID {pid}) works on this batch now. "
                                   f"Stop it first, or wait. Lock: {self.path}")
        self.path.write_text(json.dumps({"host": socket.gethostname(), "pid": os.getpid(),
                                         "since": now_text()}), encoding="utf-8")

    def release(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def _process_alive(pid: int) -> bool:
    """True when a process with this PID runs on this host."""
    if os.name == "nt":
        import subprocess

        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             capture_output=True, text=True, check=False).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
