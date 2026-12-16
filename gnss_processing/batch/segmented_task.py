"""
One task of a `segmented` batch job (D-119): join, run the notebooks, delete.

    python -m batch.segmented_task --source rrf2 --collect-id 20261118_160921_l1_a1 \
        --notebooks 00,01,02 [--signals GpsL1CA] [--min-free-gb 50] [-- extra pipeline_gui args]

Why a child process of its own: the runner starts each task as one command
with a time limit and a log.  This module keeps the three steps of one channel
block in that one command, so the runner needs no new logic, and a stop or a
time limit always reaches the cleanup step.

Steps:
1. Find the channel block with this collect id in the source (a fresh scan of
   the file names, so a task can run days after the plan).
2. Join it into `<OUTPUTS_PATH>/<tmp_subdir>/<collect id>/<experiment>/`.  That
   folder holds only this experiment, so it is experiment 0, channel 0.
3. Run `python -m pipeline_gui` on it.  The notebook results go to OUTPUTS_PATH
   as usual and stay.
4. Delete the temporary folder, also when a step fails or a stop comes.
"""

from __future__ import annotations

import argparse
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from .config import REPO_ROOT

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from utils import segment_join as sj


def tmp_dir_for(outputs_dir: Path, tmp_subdir: str, collect_id: str) -> Path:
    """
    The temporary folder of one task.

    The runner also calls this, to delete the folder when the task process was
    killed before its own cleanup ran.
    """
    return Path(outputs_dir) / tmp_subdir / collect_id


def find_channel_block(cfg: sj.SourceConfig, collect_id: str) -> tuple[sj.Block, sj.ChannelBlock]:
    """The block and the channel block with `collect_id`.  Stop when it is not there."""
    for block in sj.find_blocks(cfg, sj.scan_files(cfg)):
        for channel in block.channels:
            if channel.collect_id == collect_id:
                return block, channel
    raise sj.SegmentError(f"source '{cfg.name}' has no channel block '{collect_id}' now.")


def joined_bytes(cfg: sj.SourceConfig, channel: sj.ChannelBlock) -> int:
    """The size of the joined file, with the zero fill, before it is written."""
    _plan, summary = sj.plan_gaps(cfg, channel)
    rate = channel.files[0].samp_rate_hz
    data = sum(f.data_path.stat().st_size for f in channel.files)
    return data + round(summary["gap_total_s"] * rate) * cfg.bytes_per_sample


def _stop_on_sigterm() -> None:
    """
    Turn SIGTERM into SystemExit, so that the `finally` cleanup runs.

    Why: the runner stops a task (time limit, stop request) with SIGTERM to its
    process group.  Without this handler Python ends at once and leaves the
    temporary file of many GB on the disk.
    """
    def handler(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, handler)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m batch.segmented_task", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", required=True, help="Source name in configs/segment_sources.yml")
    parser.add_argument("--collect-id", required=True, help="Channel block id (see `python -m batch plan`)")
    parser.add_argument("--notebooks", default="00,01,02")
    parser.add_argument("--signals", help="Comma-separated SIGNAL_IDs for pipeline_gui")
    parser.add_argument("--min-free-gb", type=float, default=0.0,
                        help="Free space that must stay on the outputs disk after the join")
    parser.add_argument("--cell-timeout-s", type=int,
                        help="Time limit of one notebook cell for pipeline_gui (default: its config)")
    parser.add_argument("--config", type=Path, default=sj.DEFAULT_CONFIG)
    parser.add_argument("--outputs", type=Path, help="Default: OUTPUTS_PATH from .env")
    parser.add_argument("extra", nargs="*", help="Extra pipeline_gui arguments (after --)")
    args = parser.parse_args(argv)

    if args.outputs is None:
        from utils import environment_variables as ev
        args.outputs = Path(ev.get_outputs_path())

    _stop_on_sigterm()
    cfg = sj.load_source(args.source, args.config)
    block, channel = find_channel_block(cfg, args.collect_id)
    tmp_root = tmp_dir_for(args.outputs, cfg.tmp_subdir, args.collect_id)

    need_gb = joined_bytes(cfg, channel) / 1e9
    tmp_root.parent.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(tmp_root.parent).free / 1e9
    if free - need_gb < args.min_free_gb:
        print(f"Not enough disk: the join needs {need_gb:.1f} GB, {free:.1f} GB is free, and "
              f"{args.min_free_gb} GB must stay free (defaults.min_free_gb).", file=sys.stderr)
        return 3

    try:
        print(f"Join {args.collect_id}: {len(channel.files)} segment(s), {need_gb:.1f} GB -> {tmp_root}",
              flush=True)
        exp_dir = sj.write_experiment(cfg, block, tmp_root, only=channel.collect_id)
        print((exp_dir / "manifest.json").read_text(encoding="utf-8"), flush=True)
        cmd = [sys.executable, "-m", "pipeline_gui", "--collects", str(tmp_root),
               "--experiment", "0", "--channel", "0", "--notebooks", args.notebooks]
        if args.signals:
            cmd += ["--signals", args.signals]
        if args.cell_timeout_s is not None:
            cmd += ["--cell-timeout-s", str(args.cell_timeout_s)]
        cmd += list(args.extra)
        print("Run: " + " ".join(cmd), flush=True)
        process = subprocess.Popen(cmd, cwd=REPO_ROOT)
        try:
            return process.wait()
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait()
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
        print(f"Deleted {tmp_root}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
