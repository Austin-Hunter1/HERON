"""
Command line of the batch runner (D-117).

    python -m batch run    configs/batches/my_batch.yml [--retry-failed] [--only JOB ...]
    python -m batch plan   configs/batches/my_batch.yml     # show the tasks and commands; run nothing
    python -m batch status configs/batches/my_batch.yml     # show the state file as a table

On the lab computer, start a long batch with `scripts/start_batch.sh`, which
runs this command in a tmux session that stays alive after you log out.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import REPO_ROOT, BatchConfig, BatchConfigError, load_batch
from .jobs import CollectsCatalog, build_command, expand
from .runner import BatchPaths, run_batch
from .state import BatchState


def _folders(cfg: BatchConfig) -> tuple[Path, Path, Path]:
    """
    Return `(collects folder, outputs folder, batch folder)`.

    Why here and not in the config: the defaults come from `.env` through
    `utils.environment_variables`, which is per computer.
    """
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from utils import environment_variables as ev

    collects = cfg.collects_dir or ev.get_collects_path()
    outputs = ev.get_outputs_path()
    root = cfg.state_dir or (outputs / "batches" / cfg.batch_name)
    return collects, outputs, root


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="python -m batch", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("run", "plan", "status"))
    parser.add_argument("batch_file", type=Path)
    parser.add_argument("--retry-failed", action="store_true",
                        help="Run the failed and blocked tasks again (passed tasks never run again)")
    parser.add_argument("--only", nargs="+", metavar="JOB",
                        help="Run only these job names or task ids")
    args = parser.parse_args(argv)

    try:
        cfg = load_batch(args.batch_file)
    except BatchConfigError as exc:
        print(f"Batch file error: {exc}", file=sys.stderr)
        return 2
    collects, outputs, root = _folders(cfg)
    if not Path(collects).is_dir():
        print(f"Collects folder not found: {collects}. Set COLLECTS_PATH in .env or collects_dir "
              "in the batch file.", file=sys.stderr)
        return 2
    paths = BatchPaths(root)
    catalog = CollectsCatalog(Path(collects))
    tasks = expand(cfg, catalog)

    if args.only:
        known = {t.task_id for t in tasks} | {t.job.name for t in tasks}
        unknown = sorted(set(args.only) - known)
        if unknown:
            print(f"--only names no job or task: {unknown}", file=sys.stderr)
            return 2

    if args.action == "plan":
        print(f"Batch {cfg.batch_name}: {len(tasks)} task(s).  Folder: {root}")
        for task in tasks:
            after = f"  (after {', '.join(task.depends_on)})" if task.depends_on else ""
            if task.error:
                print(f"- {task.task_id}: CANNOT RUN: {task.error}")
                continue
            cmd = build_command(task, cfg, catalog, "python", paths.notebooks)
            print(f"- {task.task_id}{after}\n    {' '.join(cmd)}")
        return 0

    if args.action == "status":
        if not paths.state.is_file():
            print(f"No state file yet: {paths.state}. The batch has not started.")
            return 0
        # recover=False: only read.  A runner can work on a task now; this
        # command must show it as running, not as interrupted.
        state = BatchState(paths.state, [t.task_id for t in tasks], recover=False)
        for task_id, t in state.tasks.items():
            when = f"since {t.started}" if t.status == "running" else (t.finished or "")
            print(f"{task_id:<40}{t.status:<9}tries {t.attempts}  {when}  {t.message}")
        print("Totals: " + ", ".join(f"{k} {v}" for k, v in state.counts().items() if v))
        print(f"Logs: {paths.logs}")
        return 0

    print(f"Batch {cfg.batch_name}: {len(tasks)} task(s).  Folder: {root}")
    try:
        return run_batch(cfg, tasks, catalog, paths, retry_failed=args.retry_failed,
                         only=set(args.only) if args.only else None, outputs_dir=Path(outputs))
    except RuntimeError as exc:  # the lock is held by another runner
        print(f"Cannot start: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
