"""
Tests of utils/tracking_runner.py (D-120): the serial path and the worker-process
path must give each satellite exactly the same samples, in the same order.

The supervisors here are stand-ins.  Each one keeps a running hash of every
buffer it gets (start time and sample bytes).  Equal hashes on both paths show
that a worker reads, mixes down and delivers the same data as the serial loop.
The real tracking result is compared on a real collect by hand (see D-120).
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import numpy as np
import pytest

from utils import sample_streaming, tracking_runner

SAMP_RATE = 4000.0
BUFFER_MS = 100


class RecordingAdapter:
    """Stands in for a tracking channel adapter: it hashes each buffer it gets."""

    def __init__(self):
        # Text digests, not a hash object: the adapter must pickle back from a worker.
        self.digests: list[str] = []

    @property
    def buffers(self) -> int:
        return len(self.digests)

    def process_sample_buffer(self, buffer):
        h = hashlib.sha256(np.float64(buffer.start_uptime_ms).tobytes())
        h.update(np.ascontiguousarray(buffer.samples).tobytes())
        self.digests.append(h.hexdigest())


class RecordingSupervisor:
    """Stands in for a ChannelSupervisor that stays TRACKING."""

    def __init__(self, signal_id):
        self.signal_id = signal_id
        self.status = "TRACKING"
        self.adapter = RecordingAdapter()

    def check_lock(self):
        return False


def make_run(tmp_path, seconds: float = 1.0) -> tracking_runner.TrackingRun:
    """A run over a small random sc8 file with an intermediate frequency, so the mix-down matters."""
    rng = np.random.default_rng(7)
    n = int(SAMP_RATE * seconds)
    rng.integers(-20, 20, size=2 * n, dtype=np.int8).tofile(tmp_path / "x.sc8")
    params = sample_streaming.SampleParameters(bit_depth=8, is_complex=True, is_integer=True)
    return tracking_runner.TrackingRun(
        collect_filepath=tmp_path / "x.sc8", sample_params=params,
        buffer_size_samples=int(SAMP_RATE * BUFFER_MS / 1000), start_sample=0,
        num_buffers=int(seconds * 1000 // BUFFER_MS), buffer_duration_ms=BUFFER_MS,
        inter_freq_hz=250.0, samp_rate=SAMP_RATE, reacquisition_enabled=False,
        reacq_config=SimpleNamespace(), actual_track_duration_ms=int(seconds * 1000),
        coherent_duration_ms=5, signal_type=None, signals={}, acq_code_params={},
        acq_settings={}, loop_params=None,
    )


def supervisors(ids):
    return {sid: RecordingSupervisor(sid) for sid in ids}


IDS = ["G09", "G03", "G27", "G16", "G04"]


def test_split_groups_is_balanced_and_never_empty():
    assert tracking_runner.split_groups(IDS, 2) == [["G03", "G09", "G27"], ["G04", "G16"]]
    assert len(tracking_runner.split_groups(IDS, 8)) == 5
    assert tracking_runner.split_groups(IDS, 1) == [sorted(IDS)]


@pytest.mark.parametrize("processes", [2, 5])
def test_workers_deliver_the_same_samples_as_the_serial_loop(tmp_path, processes):
    run = make_run(tmp_path)
    serial = tracking_runner.track(run, supervisors(IDS), processes=1)
    parallel = tracking_runner.track(run, supervisors(IDS), processes=processes, write=lambda _t: None)
    assert list(parallel.supervisors) == IDS  # the original order comes back
    assert parallel.buffers_processed == serial.buffers_processed == 10
    for sid in IDS:
        assert parallel.supervisors[sid].adapter.buffers == 10
        assert parallel.supervisors[sid].adapter.digests == serial.supervisors[sid].adapter.digests


def test_a_worker_error_reaches_the_caller(tmp_path):
    run = make_run(tmp_path)
    sups = supervisors(IDS)
    sups["G27"].adapter = None  # process_sample_buffer on None fails in the worker
    with pytest.raises(AttributeError):
        tracking_runner.track(run, sups, processes=2, write=lambda _t: None)


@pytest.mark.parametrize("text, expected", [("", 8), ("3", 3), (" 12 ", 12)])
def test_processes_from_environment(monkeypatch, text, expected):
    monkeypatch.setenv(tracking_runner.PROCESSES_ENV_KEY, text)
    assert tracking_runner.processes_from_environment(default=8) == expected


@pytest.mark.parametrize("text", ["0", "-2", "four"])
def test_bad_processes_value_is_refused(monkeypatch, text):
    monkeypatch.setenv(tracking_runner.PROCESSES_ENV_KEY, text)
    with pytest.raises(ValueError, match=tracking_runner.PROCESSES_ENV_KEY):
        tracking_runner.processes_from_environment(default=8)
