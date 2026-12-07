"""
Tests of utils.power_timeline (D-129): raw power, peaks and pulses of segment files.

The tests write one synthetic segment in the RRF2 layout (see
tests/test_segment_join.py): Gaussian noise, with radar-like pulses every
2.5 ms in the second half only.  The tool must find the pulses, their time
step, and the time at which they start.
"""

from __future__ import annotations

import struct
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
import yaml

from tests.test_segment_join import SOURCE_TEMPLATE
from utils import power_timeline as pt
from utils import segment_join as sj

RATE_MSPS = 0.1          # 100 samples per 1 ms record
SPR = 100
RECORDS = 2000           # 2 s
PULSE_STEP_MS = 2.5
START = datetime(2026, 11, 19, 15, 40, 0, tzinfo=UTC)
RECORD = struct.Struct("<IddB")


def make_cfg(tmp_path, **overrides):
    raw = yaml.safe_load(pt.DEFAULT_CONFIG.read_text(encoding="utf-8"))
    raw.update({"chunk_records": 300, **overrides})  # chunks that cut the file
    path = tmp_path / "power_timeline.yml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


@pytest.fixture
def setup(tmp_path):
    """A source with one L1 A1 segment: noise, then pulses from 1.0 s."""
    root = tmp_path / "data"
    (root / "l1").mkdir(parents=True)
    (root / "l2").mkdir(parents=True)
    src_path = tmp_path / "segment_sources.yml"
    src_path.write_text(yaml.safe_dump({"sources": {"test": {"root": str(root), **SOURCE_TEMPLATE}}}),
                        encoding="utf-8")

    rng = np.random.default_rng(1)
    iq = np.clip(np.round(rng.normal(0, 8, (RECORDS * SPR, 2))), -128, 127)
    pulse_at = np.arange(1000.0, RECORDS, PULSE_STEP_MS)  # ms
    for t_ms in pulse_at:
        k = int(round(t_ms * SPR))
        iq[k:k + 2] = 127  # a 20 us pulse at the ADC limit
    stem = f"GPSL1_1575.42_{RATE_MSPS}_A1_20261119_154000_000001_USRP1_GPSL1"
    radio0 = 500.0
    host0 = START.timestamp()
    with open(root / "l1" / f"{stem}.usrp", "wb") as f:
        # Host times with 3 ms of jitter: the tool must use the radio time.
        jitter = rng.uniform(0, 0.003, RECORDS)
        f.writelines(RECORD.pack(i, radio0 + i * 1e-3, host0 + i * 1e-3 + jitter[i], 0) for i in range(RECORDS))
    iq.astype(np.int8).tofile(root / "l1" / f"{stem}.sc8")
    # An empty L2 segment: no recording that minute.
    empty = "GPSL2_1227.6_0.1_A1_20261119_154000_000001_USRP2_GPSL2"
    (root / "l2" / f"{empty}.usrp").write_bytes(b"")
    (root / "l2" / f"{empty}.sc8").write_bytes(b"")
    return sj.load_source("test", src_path), pt.load_config(make_cfg(tmp_path)), len(pulse_at)


def run(setup, start=START, end=START + timedelta(seconds=2)):
    src, cfg, _ = setup
    files = pt.select_files(sj.scan_files(src), start, end, None, None)
    return pt.analyse(src, files, start, end, cfg)


def test_pulses_are_found_with_their_start_and_step(setup):
    (tl,) = run(setup)
    cols = tl.columns(0.001)
    assert tl.label == "l1_a1"
    assert tl.pulses_total == setup[2]
    assert np.nansum(cols["pulses_per_s"][:10]) <= 1 * 10  # noise only: about no pulses
    assert np.nanmedian(cols["pulses_per_s"][10:]) == pytest.approx(1000 / PULSE_STEP_MS, rel=0.15)
    d = pt.pulse_intervals_ms(tl.pulse_times(), 20.0)
    assert np.median(d) == pytest.approx(PULSE_STEP_MS, abs=0.01)  # radio time: no jitter


def test_power_peak_and_rail_change_with_the_pulses(setup):
    (tl,) = run(setup)
    cols = tl.columns(0.001)
    assert np.nanmean(cols["power_db"][:10]) == pytest.approx(10 * np.log10(2 * 64), abs=0.5)
    assert np.nanmin(cols["peak_to_mean_db"][10:]) > np.nanmax(cols["peak_to_mean_db"][:10])
    assert np.nanmax(cols["rail_fraction"][:10]) < 1e-3
    assert np.nanmin(cols["rail_fraction"][10:]) > 1e-3


def test_window_keeps_only_its_records(setup):
    (tl,) = run(setup, START + timedelta(seconds=0.5), START + timedelta(seconds=1.5))
    assert int(tl.records.sum()) == pytest.approx(1000, abs=2)


def test_window_with_no_samples_gives_no_timeline(setup):
    assert run(setup, START + timedelta(seconds=10), START + timedelta(seconds=20)) == []


def test_band_filter_and_empty_segments(setup):
    src, _, _ = setup
    files = sj.scan_files(src)
    assert pt.select_files(files, START, START + timedelta(seconds=2), {"L2"}, None) == []
    assert len(pt.select_files(files, START, START + timedelta(seconds=2), None, {"A1"})) == 1


def test_saved_pulses_are_capped(setup, tmp_path):
    src, _, n = setup
    cfg = pt.load_config(make_cfg(tmp_path, max_pulses_saved=10))
    files = pt.select_files(sj.scan_files(src), START, START + timedelta(seconds=2), None, None)
    (tl,) = pt.analyse(src, files, START, START + timedelta(seconds=2), cfg)
    assert tl.pulses_total == n and len(tl.pulse_times()) == 10


def test_outputs_are_written(setup, tmp_path):
    timelines = run(setup)
    out = pt.write_outputs(tmp_path / "out", timelines, setup[1], 0.001, START,
                           START + timedelta(seconds=2), [(START, START + timedelta(seconds=1))], "t")
    names = {p.name for p in out.iterdir()}
    assert {"l1_a1.csv", "l1_a1.npz", "timeline.png", "pulse_intervals.png", "summary.json"} <= names


def test_command_line(setup, tmp_path):
    out = tmp_path / "cli"
    code = pt.main(["--source", "test", "--sources-config", str(tmp_path / "segment_sources.yml"),
                    "--config", str(tmp_path / "power_timeline.yml"), "--name", "t", "--out", str(out),
                    "--start", "2026-11-19T15:40:00", "--end", "2026-11-19T15:40:02"])
    assert code == 0 and (out / "summary.json").is_file()


@pytest.mark.parametrize(("key", "value", "text"), [
    ("bin_s", 0, "bin_s"),
    ("pulse_probability", 1.5, "pulse_probability"),
    ("rail_abs", "x", "rail_abs"),
    ("chunk_records", 2.5, "chunk_records"),
    ("out_subdir", "", "out_subdir"),
    ("interval_bin_ms", 50.0, "interval_bin_ms"),
])
def test_bad_config_is_refused(tmp_path, key, value, text):
    with pytest.raises(pt.TimelineError, match=text):
        pt.load_config(make_cfg(tmp_path, **{key: value}))


def test_the_shipped_config_is_valid():
    cfg = pt.load_config()
    assert cfg.pulse_factor == pytest.approx(13.8155, abs=1e-3)


def test_the_shipped_1ms_config_is_valid():
    cfg = pt.load_config(pt.REPO_ROOT / "configs" / "power_timeline_1ms.yml")
    assert cfg.bin_s == pytest.approx(0.001)


def test_1ms_points_hold_one_record_each(setup, tmp_path):
    src, _, _ = setup
    cfg = pt.load_config(make_cfg(tmp_path, bin_s=0.001))
    files = pt.select_files(sj.scan_files(src), START, START + timedelta(seconds=2), None, None)
    (tl,) = pt.analyse(src, files, START, START + timedelta(seconds=2), cfg)
    assert np.median(tl.records[tl.records > 0]) == 1
