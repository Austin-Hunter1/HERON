"""
The tracking loop of notebook 01, with an option to track the satellites in
worker processes (D-120).

Why this module exists: the loop used to live in the notebook cell.  It already
ran the correlation of each satellite in a thread pool, but each coherent
interval also runs Python code (interval bounds, loop filters) that holds the
GIL.  A measurement on 8 GPS L1 C/A satellites at 5 MS/s used only 1.6 to 2.0
cores of 16.  Worker processes do not share a GIL, so they use more cores.

How the process path works:
1. The satellites are split into groups, one group for each worker.
2. Each worker opens the same file, reads the same buffers, does the same
   mix-down, and runs the same per-buffer steps for its own satellites.
3. Each worker returns its supervisors.  The caller then does the gap
   consensus and the merge, as before.

Each satellite gets the same samples and the same steps in the same order, so
the results are the same as on the serial path.  `tests/test_tracking_runner.py`
checks this.

On Linux the workers are forked: they get the compiled numba kernels and the
inputs from the parent's memory, and only the results are pickled.  On other
systems they are spawned, and the inputs must be picklable too.
"""

from __future__ import annotations

import multiprocessing
import os
import sys
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from tqdm import tqdm

from utils import sample_streaming

PROCESSES_ENV_KEY = "GNSS_TRACKING_PROCESSES"
"""Environment key that sets the number of tracking processes (D-120).  The
batch start script sets it after it asks the user."""


@dataclass
class TrackingRun:
    """The fixed inputs of one tracking run (the values of the notebook cells above it)."""

    collect_filepath: Any
    sample_params: Any
    buffer_size_samples: int
    start_sample: int
    num_buffers: int
    buffer_duration_ms: int
    inter_freq_hz: float
    samp_rate: float
    reacquisition_enabled: bool
    reacq_config: Any
    actual_track_duration_ms: int
    coherent_duration_ms: int
    signal_type: Any
    signals: dict
    acq_code_params: dict
    acq_settings: dict
    loop_params: Any


@dataclass
class TrackingResult:
    """What the loop gives back: the supervisors, the buffer count and the log lines."""

    supervisors: dict
    buffers_processed: int
    messages: list[tuple[float, str]] = field(default_factory=list)
    """(uptime in ms, text) of each lock loss, give-up and re-acquisition."""


def processes_from_environment(default: int) -> int:
    """
    The number of tracking processes: `GNSS_TRACKING_PROCESSES` when it is set,
    else `default`.  Stop with a clear message when the value is not a whole
    number of 1 or more.
    """
    text = os.environ.get(PROCESSES_ENV_KEY, "").strip()
    if not text:
        return default
    try:
        value = int(text)
    except ValueError:
        raise ValueError(f"{PROCESSES_ENV_KEY} must be a whole number, got {text!r}.") from None
    if value < 1:
        raise ValueError(f"{PROCESSES_ENV_KEY} must be 1 or more, got {value}.")
    return value


def split_groups(signal_ids: list[str], processes: int) -> list[list[str]]:
    """
    Split the satellites into at most `processes` groups of almost equal size.

    Round-robin over the sorted ids, so each group gets a mix of the order the
    acquisition gave.  An empty group is never made.
    """
    ordered = sorted(signal_ids)
    count = max(1, min(processes, len(ordered)))
    return [ordered[i::count] for i in range(count)]


def _track_loop(run: TrackingRun, supervisors: dict, *, threads: int, show_progress: bool,
                write: Callable[[str], None]) -> TrackingResult:
    """
    The per-buffer loop.  It is the loop of the notebook cell, moved here as it was.

    `threads` > 1 runs the correlation of the tracking channels in a thread pool
    (the old behavior); 1 runs them one after the other, which a worker process
    uses because it already has its own core.
    """
    messages: list[tuple[float, str]] = []

    def note(uptime_ms: float, text: str) -> None:
        messages.append((uptime_ms, text))
        write(text)

    buffers_processed = 0
    executor = ThreadPoolExecutor(max_workers=threads) if threads > 1 else None
    try:
        with sample_streaming.FileSampleStream(
            run.collect_filepath,
            run.sample_params,
            run.buffer_size_samples,
            start_sample=run.start_sample,  # same point in the file acquisition searched
        ) as sample_stream:
            buffers = sample_stream.sample_buffer_generator()
            # mininterval: a progress bar that redraws many times a second leaves
            # hundreds of separate output chunks in the saved notebook.
            progress = tqdm(buffers, total=run.num_buffers, mininterval=2.0, disable=not show_progress)
            for i_buffer, buffer_samples in enumerate(progress):
                if i_buffer >= run.num_buffers:
                    break

                # Advance the mixing phase with elapsed time so the sinusoid stays
                # continuous across buffers; a reset each buffer would inject a
                # phase step for the PLL to chase.
                uptime_ms = i_buffer * run.buffer_duration_ms
                sample_streaming.mixdown_samples(
                    buffer_samples,
                    buffer_samples,
                    run.samp_rate,
                    initial_phase_cycles=run.inter_freq_hz * (uptime_ms * 1e-3),
                    freq_hz=run.inter_freq_hz,
                )
                sample_buffer = sample_streaming.SampleBuffer(
                    samples=buffer_samples,
                    start_uptime_ms=uptime_ms,
                    samp_rate=run.samp_rate,
                )

                # Correlation of every TRACKING channel.  Each channel has its own
                # correlator and outputs; they share only the read-only buffer.
                tracking_ids = [sid for sid, sup in supervisors.items() if sup.status == "TRACKING"]
                if executor is not None:
                    futures = [executor.submit(supervisors[sid].adapter.process_sample_buffer, sample_buffer)
                               for sid in tracking_ids]
                    for future in futures:
                        future.result()  # re-raise a worker exception here, not silently
                else:
                    for sid in tracking_ids:
                        supervisors[sid].adapter.process_sample_buffer(sample_buffer)

                # Lock checks and re-acquisition: cheap, and each step changes only
                # its own supervisor.  Done one at a time, in a fixed order.
                for signal_id, sup in supervisors.items():
                    if sup.status == "TRACKING":
                        if run.reacquisition_enabled and sup.check_lock():
                            note(uptime_ms,
                                 f"[{uptime_ms / 1e3:8.1f} s] {signal_id}: lost lock "
                                 f"(C/N0 below {run.reacq_config.cn0_floor_dbhz:.0f} dB-Hz for "
                                 f"{run.reacq_config.bad_streak_to_declare_lost} estimates); "
                                 f"searching +/-{run.reacq_config.doppler_margin_hz:.0f} Hz around "
                                 f"{sup.last_good_doppler_hz:+.0f} Hz")
                    elif run.reacquisition_enabled and sup.status == "SEARCHING":
                        if sup.give_up_if_stale(uptime_ms):
                            # One narrow re-acquisition is a real FFT search (seconds
                            # on L5), so a satellite that is gone is not retried forever.
                            note(uptime_ms,
                                 f"[{uptime_ms / 1e3:8.1f} s] {signal_id}: giving up "
                                 f"after {sup.attempts_since_lost} attempt(s) over "
                                 f"{(uptime_ms - sup.lost_at_uptime_ms) / 1e3:.1f} s; "
                                 "no further re-acquisition attempts will be made")
                        elif uptime_ms >= sup.next_retry_uptime_ms:
                            remaining_ms = run.actual_track_duration_ms - uptime_ms
                            remaining_capacity = max(1, int(remaining_ms // run.coherent_duration_ms))
                            reacquired = sup.try_reacquire(
                                run.signal_type,
                                run.signals[signal_id],
                                run.acq_code_params[signal_id],
                                buffer_samples,
                                uptime_ms,
                                run.samp_rate,
                                run.acq_settings,
                                run.loop_params,
                                remaining_capacity,
                            )
                            if reacquired:
                                # The dwell used part of this buffer; feed the whole
                                # buffer to the new channel so it misses nothing after it.
                                sup.adapter.process_sample_buffer(sample_buffer)
                                note(uptime_ms,
                                     f"[{uptime_ms / 1e3:8.1f} s] {signal_id}: RE-ACQUIRED after "
                                     f"{sup.attempts_since_lost} attempt(s), Doppler "
                                     f"{sup.last_good_doppler_hz:+.0f} Hz")
                buffers_processed += 1
    finally:
        if executor is not None:
            executor.shutdown()
    return TrackingResult(supervisors, buffers_processed, messages)


# Inputs of the forked workers.  Set just before the pool starts; a forked child
# reads them from the parent's memory, so they are never pickled.
_FORK_INPUTS: tuple[TrackingRun, dict] | None = None


def _worker(group: list[str], inputs: tuple[TrackingRun, dict] | None) -> TrackingResult:
    """
    Track one group of satellites in a worker process.

    `inputs` is None for a forked worker (it reads `_FORK_INPUTS`) and the
    pickled inputs for a spawned worker.
    """
    run, supervisors = inputs if inputs is not None else _FORK_INPUTS  # type: ignore[misc]
    mine = {sid: supervisors[sid] for sid in group}
    return _track_loop(run, mine, threads=1, show_progress=False, write=lambda _text: None)


def track(run: TrackingRun, supervisors: dict, *, processes: int = 1,
          write: Callable[[str], None] | None = None) -> TrackingResult:
    """
    Run the tracking loop over the whole span.  Return the supervisors in their
    original order, the number of buffers read, and the log lines.

    `processes` <= 1, or one satellite only: the serial path in this process
    (correlation in threads, a live progress bar).  More: worker processes, at
    most one per satellite.  The workers show no progress bar; this function
    prints one line when each worker ends.
    """
    global _FORK_INPUTS
    say = write or print
    groups = split_groups(list(supervisors), processes)
    if len(groups) <= 1:
        threads = min(len(supervisors), os.cpu_count() or 4) or 1
        return _track_loop(run, supervisors, threads=threads, show_progress=True,
                           write=lambda text: tqdm.write(text))

    use_fork = sys.platform.startswith("linux")
    context = multiprocessing.get_context("fork" if use_fork else "spawn")
    say(f"Tracking {len(supervisors)} satellite(s) in {len(groups)} worker process(es) "
        f"({'fork' if use_fork else 'spawn'}): " + "; ".join(", ".join(g) for g in groups))
    _FORK_INPUTS = (run, supervisors)
    results: list[TrackingResult] = []
    try:
        with ProcessPoolExecutor(max_workers=len(groups), mp_context=context) as pool:
            futures = [pool.submit(_worker, group, None if use_fork else (run, supervisors))
                       for group in groups]
            for index, future in enumerate(futures):
                result = future.result()  # re-raise a worker exception here
                say(f"  worker {index + 1}/{len(groups)} done: {', '.join(groups[index])} "
                    f"({result.buffers_processed} buffers)")
                results.append(result)
    finally:
        _FORK_INPUTS = None

    merged: dict = {}
    for result in results:
        merged.update(result.supervisors)
    ordered = {sid: merged[sid] for sid in supervisors}
    messages = sorted((m for r in results for m in r.messages), key=lambda m: m[0])
    for _uptime, text in messages:
        say(text)
    # All workers read the same file and span, so they read the same buffer count.
    return TrackingResult(ordered, min(r.buffers_processed for r in results), messages)
