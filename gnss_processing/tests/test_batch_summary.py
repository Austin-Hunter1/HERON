"""Tests of utils.batch_summary (D-127): the batch report reads only reports/ and tracking/."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import h5py
import numpy as np
import pytest
import yaml

from utils import batch_summary as bs

EXP = "rrf2_20261118_160921"


def _load_raw(raw: dict, folder: Path) -> bs.SummaryConfig:
    """Write `raw` as a config file in `folder` and load it."""
    target = folder / "batch_summary_test.yml"
    target.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return bs.load_config(target)


def write_notebook(path: Path, errors: int = 0, text: str = "") -> None:
    """An executed notebook with `errors` error outputs and `text` printed."""
    outputs = [{"output_type": "stream", "name": "stdout", "text": [text]}]
    outputs += [{"output_type": "error", "ename": "ValueError", "evalue": "x", "traceback": []}] * errors
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"cells": [{"cell_type": "code", "source": "", "outputs": outputs}]}),
                    encoding="utf-8")


def write_report(outputs: Path, collect_id: str, created: str, notebooks: dict[str, tuple[int, str]],
                 duration_ms: int = 285_000) -> Path:
    """A report folder as pipeline_gui writes it: run_settings.json and notebooks/."""
    run = outputs / "reports" / EXP / f"{collect_id}_{created.replace(':', '').replace('-', '')}"
    run.mkdir(parents=True)
    (run / "run_settings.json").write_text(json.dumps({
        "created": created, "experiment": EXP, "collect_id": collect_id,
        "request": {"track_duration_ms": duration_ms}}), encoding="utf-8")
    for name, (errors, text) in notebooks.items():
        write_notebook(run / "notebooks" / f"{name}.ipynb", errors, text)
    return run


def write_tracking(outputs: Path, name: str, sats: dict[str, float]) -> Path:
    """A tracking file with one group for each satellite, `sats` = duration [s]."""
    path = outputs / "tracking" / EXP / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with h5py.File(path, "w") as f:
        for sat, duration in sats.items():
            g = f.create_group(sat)
            g["uptime_epoch_ms"] = np.linspace(0.0, duration * 1e3, 11)
            g["cn0_uptime_ms"] = np.linspace(0.0, duration * 1e3, 5)
            g["cn0_dbhz"] = np.full((5, 2), 40.0)
    return path


FIX_TEXT = "epochs solved  2,850 of 2,850\nresidual RMS about the line  28.82 m\n"


@pytest.fixture
def outputs(tmp_path):
    """One L1 collect of A1: L1 C/A fix, L1C tracked with failed nav, B1C no signal, E1 not run."""
    out = tmp_path / "outputs"
    old = write_report(out, "20261118_160921_l1_a1", "2026-12-02T10:00:00", {"01_GpsL1CA": (3, "")})
    write_report(out, "20261118_160921_l1_a1", "2026-12-03T10:00:00", {
        "01_GpsL1CA": (0, ""), "02_GpsL1CA": (0, FIX_TEXT),
        "01_GpsL1C": (0, ""), "02_GpsL1C": (11, ""),
        "01_BdsB1C": (0, ""),
    })
    write_tracking(out, "l1_a1_GPS_L1CA_0-285s.h5", {"G03": 285.0, "G16": 285.0, "G26": 1.7})
    write_tracking(out, "l1_a1_GPS_L1C_0-285s.h5", {"G04": 285.0})
    assert old.is_dir()
    return out


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_the_shipped_config_loads():
    c = bs.load_config()
    assert [s.id for s in c.signals][:2] == ["GPS_L1CA", "GPS_L1C"]
    assert c.antennas == ("a1", "a2")
    assert set(c.status_colors) == set(bs.STATUSES)


@pytest.mark.parametrize("key, value, message", [
    ("signals", [], "signals"),
    ("signals", [{"id": "X", "label": "X", "band": "l1"}], "signals\\[0\\]"),
    ("antennas", "a1", "antennas"),
    ("min_channel_s", -1, "min_channel_s"),
    ("min_channel_s", True, "min_channel_s"),
    ("cn0_range_dbhz", [50, 20], "cn0_range_dbhz"),
    ("session_gap_min", 0, "session_gap_min"),
    ("status_colors", {"fix": "red"}, "status_colors"),
])
def test_a_bad_config_value_is_named(tmp_path, key, value, message):
    raw = yaml.safe_load(bs.DEFAULT_CONFIG.read_text(encoding="utf-8"))
    raw[key] = value
    with pytest.raises(bs.SummaryError, match=message):
        _load_raw(raw, tmp_path)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def test_collect_id_gives_start_band_and_antenna():
    start, band, antenna = bs.parse_collect_id("20261118_160921_l1_a2")
    assert start == datetime(2026, 11, 18, 16, 9, 21, tzinfo=UTC)
    assert (band, antenna) == ("l1", "a2")
    assert bs.parse_collect_id("dual_L1CA_20261001_112454_flight") is None


def test_fix_lines_are_read_from_notebook_02_text():
    assert bs.parse_fix(FIX_TEXT) == (2850, 2850, 28.82)
    assert bs.parse_fix("no fix here") == (None, None, None)


def test_a_notebook_counts_its_error_outputs(tmp_path):
    write_notebook(tmp_path / "nb.ipynb", errors=2, text="hello")
    assert bs.read_notebook(tmp_path / "nb.ipynb") == (2, "hello")
    assert bs.read_notebook(tmp_path / "absent.ipynb") is None


def test_the_newest_report_of_a_collect_wins(outputs):
    found = bs.newest_reports(outputs / "reports", [EXP])
    run, settings = found["20261118_160921_l1_a1"]
    assert settings["created"] == "2026-12-03T10:00:00"


def test_l1c_and_l1ca_tracking_files_are_kept_apart(outputs):
    l1c = bs.find_tracking_file(outputs / "tracking", EXP, "20261118_160921_l1_a1", "GPS_L1C")
    l1ca = bs.find_tracking_file(outputs / "tracking", EXP, "20261118_160921_l1_a1", "GPS_L1CA")
    assert l1c.name == "l1_a1_GPS_L1C_0-285s.h5"
    assert l1ca.name == "l1_a1_GPS_L1CA_0-285s.h5"


def test_cn0_is_the_sum_of_the_components(outputs):
    path = outputs / "tracking" / EXP / "l1_a1_GPS_L1C_0-285s.h5"
    (ch,) = bs.read_channels(path)
    assert ch.sat_id == "G04" and ch.duration_s == pytest.approx(285.0)
    assert ch.cn0_dbhz == pytest.approx(40.0 + 10 * np.log10(2))  # two equal components: +3 dB


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


def test_each_signal_gets_its_result(outputs):
    entries = bs.collect_entries(outputs, "rrf2_*", bs.load_config())
    by_signal = {e.signal.id: e for e in entries}
    assert set(by_signal) == {"GPS_L1CA", "GPS_L1C", "BDS_B1C", "GAL_E1"}  # L1 only: no L2C
    l1ca = by_signal["GPS_L1CA"]
    assert l1ca.status == "fix"
    assert l1ca.sat_ids == ["G03", "G16"]  # G26 (1.7 s) is under min_channel_s
    assert (l1ca.epochs_solved, l1ca.rms_m) == (2850, 28.82)
    assert by_signal["GPS_L1C"].status == "tracked"
    assert by_signal["BDS_B1C"].status == "no_signal"
    assert by_signal["GAL_E1"].status == "not_run"
    assert l1ca.duration_s == pytest.approx(285.0)


def test_no_matching_experiment_is_an_error(outputs):
    with pytest.raises(bs.SummaryError, match="no experiment folder"):
        bs.collect_entries(outputs, "flights_*", bs.load_config())


def test_a_long_gap_starts_a_new_session():
    spec = bs.load_config().signals[0]
    t0 = datetime(2026, 11, 18, 16, 0, tzinfo=UTC)

    def entry(minutes, duration_min):
        return bs.Entry(EXP, "x", "a1", spec, t0 + timedelta(minutes=minutes), duration_min * 60.0)

    groups = bs.sessions([entry(0, 5), entry(6, 5), entry(300, 10)], gap_min=60)
    assert [len(g) for g in groups] == [2, 1]


def test_the_report_writes_pdf_csv_and_pages(outputs, tmp_path):
    out = bs.make_report(outputs, "rrf2_*", "test", bs.load_config(), tmp_path / "report")
    names = {p.name for p in out.iterdir()}
    assert {"summary.pdf", "summary.csv", "00_summary.png", "01_timeline.png", "02_matrix.png",
            f"block_{EXP}.png"} <= names
    rows = (out / "summary.csv").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1 + 4
