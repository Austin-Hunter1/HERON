"""
Tests of the segment join (D-119) and of the `segmented` batch job kind.

The tests make small synthetic segment files in the RRF2 layout: a .sc8 data
file and a .usrp index with one 21-byte record per 1 ms.  The sample rate is
4 kS/s, so one record holds 4 samples (8 bytes).  No real data is needed.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

import numpy as np
import pytest
import yaml

from batch.config import BatchConfigError, load_batch
from batch.jobs import build_command, expand
from batch.runner import remove_segment_tmp
from batch.segmented_task import find_channel_block, joined_bytes, tmp_dir_for
from utils import segment_join as sj

RATE_MSPS = 0.004
SAMPLES_PER_RECORD = 4
RECORD = struct.Struct("<IddB")
SOURCE_TEMPLATE = {
    "band_dirs": {"L1": "l1", "L2": "l2"},
    "name_pattern": (r"^GPS(?P<band>L[125])_(?P<freq_mhz>[0-9.]+)_(?P<rate_msps>[0-9.]+)_"
                     r"(?P<antenna>A[0-9]+)_(?P<date>[0-9]{8})_(?P<time>[0-9]{6})_(?P<field>[0-9]{6})_"
                     r"(?P<device>USRP[0-9]+)_(?P<tag>[A-Z0-9]+)$"),
    "data_suffix": ".sc8", "index_suffix": ".usrp", "record_struct": "<IddB",
    "record_duration_s": 0.001, "device_time_field": 1, "host_time_field": 2, "flag_field": 3,
    "sample_format": {"bit_depth": 8, "is_complex": True, "is_integer": True, "is_signed": True,
                      "is_i_lsb": True},
    "gap_tolerance_s": 1.0e-6, "group_window_s": 60, "tmp_subdir": "tmp_join",
    "drop_flagged_records": True,
}


def write_source(tmp_path: Path, **overrides) -> Path:
    """Write a segment_sources.yml whose source 'test' has its root in tmp_path."""
    root = tmp_path / "data"
    for folder in ("l1", "l2"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    path = tmp_path / "segment_sources.yml"
    path.write_text(yaml.safe_dump({"sources": {"test": {"root": str(root), **SOURCE_TEMPLATE, **overrides}}}),
                    encoding="utf-8")
    return path


def segment(tmp_path: Path, band: str, antenna: str, hhmmss: str, radio_times: list[float],
            *, fill: int = 1, flag: int | list[int] = 0, extra_bytes: int = 0, part: int = 0,
            subdir: str | None = None) -> None:
    """
    Write one segment.  `radio_times` gives the radio time of each record; an
    empty list makes an empty segment (a minute with no recording).  `part`
    adds the first bytes of a record that was not finished (a recorder stop).
    `flag` is one flag for all records, or one flag for each record.
    `subdir` is the folder under data/ (default: the band, as in RRF2).
    """
    flags = flag if isinstance(flag, list) else [flag] * len(radio_times)
    stem = f"GPS{band}_1575.42_{RATE_MSPS}_{antenna}_20261118_{hhmmss}_000001_USRP1_GPS{band}"
    folder = tmp_path / "data" / (band.lower() if subdir is None else subdir)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"{stem}.usrp", "wb") as f:
        f.writelines(RECORD.pack(i, t, 1.8e9 + t, fl) for i, (t, fl) in enumerate(zip(radio_times, flags, strict=True)))
        f.write(RECORD.pack(len(radio_times), 0.0, 0.0, 0)[:part])
    data = np.full(len(radio_times) * SAMPLES_PER_RECORD * 2 + extra_bytes, fill, dtype=np.int8)
    data.tofile(folder / f"{stem}.sc8")


def ms(start: float, count: int) -> list[float]:
    """Radio times of `count` records with no gap, from `start` seconds."""
    return [start + 0.001 * i for i in range(count)]


@pytest.fixture
def source(tmp_path):
    """Two L1 A1 blocks (cut by an empty minute) and one L2 A1 block in parallel."""
    path = write_source(tmp_path)
    segment(tmp_path, "L1", "A1", "160000", ms(100.0, 5), fill=1)
    segment(tmp_path, "L1", "A1", "160100", ms(100.010, 3), fill=2)   # 5 ms gap before it
    segment(tmp_path, "L1", "A1", "160200", [])                        # end of block
    segment(tmp_path, "L1", "A1", "160300", ms(300.0, 4), fill=3)
    segment(tmp_path, "L2", "A1", "160000", ms(100.0, 6), fill=4)
    return sj.load_source("test", path)


# ---------------------------------------------------------------- scan and blocks

def test_scan_reads_name_fields_and_record_counts(source):
    files = sj.scan_files(source)
    assert len(files) == 5
    first = min((f for f in files if f.band == "L1"), key=lambda f: f.name_time)
    assert first.antenna == "A1" and first.records == 5
    assert first.samp_rate_hz == pytest.approx(4000.0)
    assert first.center_freq_hz == pytest.approx(1575.42e6)


def test_blocks_are_cut_at_empty_files(source):
    blocks = sj.find_blocks(source, sj.scan_files(source))
    ids = [[c.collect_id for c in b.channels] for b in blocks]
    # The L2 block runs at the same time as the first L1 block: one experiment.
    assert ids == [["20261118_160000_l1_a1", "20261118_160000_l2_a1"], ["20261118_160300_l1_a1"]]
    assert len(blocks[0].channels[0].files) == 2
    assert blocks[1].experiment == "test_20261118_160300"


def test_date_filter(source):
    assert sj.find_blocks(source, sj.scan_files(source), {"20261119"}) == []


def test_flat_folder_with_both_bands_is_read_once_per_band(tmp_path):
    """The 2026-12-11 SeNSe UAV data has L1 and L2 in one folder (D-130).
    One source for each band, with band_dirs '.' and the band fixed in the
    name pattern, must read each file once and give it the right band."""
    for band in ("L1", "L2"):
        segment(tmp_path, band, "A1", "160000", ms(100.0, 5), subdir="flat")
    pattern = SOURCE_TEMPLATE["name_pattern"]
    files = {}
    for band in ("L1", "L2"):
        path = write_source(tmp_path, band_dirs={band: "flat"},
                            name_pattern=pattern.replace("L[125]", band))
        files[band] = sj.scan_files(sj.load_source("test", path))
    assert [f.band for f in files["L1"]] == ["L1"]
    assert [f.band for f in files["L2"]] == ["L2"]
    assert files["L1"][0].data_path.name.startswith("GPSL1_")


# ---------------------------------------------------------------- join

def test_gap_is_filled_with_zero_samples(source, tmp_path):
    block = sj.find_blocks(source, sj.scan_files(source))[0]
    exp = sj.write_experiment(source, block, tmp_path / "out", only="20261118_160000_l1_a1")
    data = np.fromfile(exp / "20261118_160000_l1_a1.sc8", dtype=np.int8)
    per_ms = SAMPLES_PER_RECORD * 2
    # 5 records of 1, then a 5 ms gap of zeros, then 3 records of 2.
    expected = np.concatenate([np.full(5 * per_ms, 1), np.zeros(5 * per_ms), np.full(3 * per_ms, 2)])
    np.testing.assert_array_equal(data, expected.astype(np.int8))
    manifest = json.loads((exp / "manifest.json").read_text(encoding="utf-8"))
    assert manifest[0]["gaps"][0]["gap_s"] == pytest.approx(0.005)
    assert manifest[0]["duration_s"] == pytest.approx(0.013)
    assert joined_bytes(source, block.channels[0]) == data.size


def overflow_block(tmp_path, **overrides):
    """
    One channel with the RRF2 overflow pattern (19 November): 4 good records,
    3 records with flag 8 and wrong times (steps 1.19, 0.41, 0.41 ms), then the
    time jumps and steps by 1 ms on a new grid.  Each record has its own fill
    value, so the test can see which records were written.
    """
    cfg = sj.load_source("test", write_source(tmp_path, **overrides))
    times = ms(10.0, 4) + [10.00419, 10.0046, 10.00501] + ms(10.070, 3)
    flags = [0] * 4 + [8] * 3 + [0] * 3
    stem = "GPSL1_1575.42_0.004_A1_20261118_160000_000001_USRP1_GPSL1"
    folder = tmp_path / "data" / "l1"
    with open(folder / f"{stem}.usrp", "wb") as f:
        f.writelines(RECORD.pack(i, t, 1.8e9 + t, fl) for i, (t, fl) in enumerate(zip(times, flags, strict=True)))
    np.repeat(np.arange(1, 11, dtype=np.int8), SAMPLES_PER_RECORD * 2).tofile(folder / f"{stem}.sc8")
    return cfg, sj.find_blocks(cfg, sj.scan_files(cfg))[0]


def test_overflow_records_are_dropped_and_the_gap_is_filled(tmp_path):
    cfg, block = overflow_block(tmp_path)
    _plan, summary = sj.plan_gaps(cfg, block.channels[0])
    assert summary["records_with_flag"] == 3
    assert summary["dropped_flagged"] == [{"file": block.channels[0].files[0].data_path.name,
                                           "record": 4, "records": 3}]
    # The last good record starts at 10.003 s and ends at 10.004 s; the next is at 10.070 s.
    assert [g["gap_s"] for g in summary["gaps"]] == [pytest.approx(0.066)]
    exp = sj.write_experiment(cfg, block, tmp_path / "out")
    data = np.fromfile(exp / f"{block.channels[0].collect_id}.sc8", dtype=np.int8)
    per_ms = SAMPLES_PER_RECORD * 2
    expected = np.concatenate([np.repeat(np.arange(1, 5), per_ms), np.zeros(66 * per_ms),
                               np.repeat(np.arange(8, 11), per_ms)]).astype(np.int8)
    np.testing.assert_array_equal(data, expected)


def test_flagged_records_stop_the_join_when_dropping_is_off(tmp_path):
    cfg, block = overflow_block(tmp_path, drop_flagged_records=False)
    with pytest.raises(sj.SegmentError, match="goes back"):
        sj.plan_gaps(cfg, block.channels[0])


def test_drop_flagged_records_must_be_a_bool(tmp_path):
    with pytest.raises(sj.SegmentError, match="drop_flagged_records"):
        sj.load_source("test", write_source(tmp_path, drop_flagged_records="yes"))


def test_size_mismatch_stops_the_join(tmp_path):
    """A data file shorter than its index: records are missing, so the join stops.
    (A data file that is too long at a run end is dropped, D-132.)"""
    cfg = sj.load_source("test", write_source(tmp_path))
    segment(tmp_path, "L1", "A1", "160000", ms(0.0, 3), extra_bytes=-5)
    block = sj.find_blocks(cfg, sj.scan_files(cfg))[0]
    with pytest.raises(sj.SegmentError, match="bytes"):
        sj.plan_gaps(cfg, block.channels[0])


def test_recorder_restart_starts_a_new_channel_block(tmp_path):
    """The radio time goes back with no empty file between: a new run, a new block."""
    cfg = sj.load_source("test", write_source(tmp_path))
    segment(tmp_path, "L1", "A1", "160000", ms(10.0, 3))
    segment(tmp_path, "L1", "A1", "160030", ms(5.0, 3))
    blocks = sj.find_blocks(cfg, sj.scan_files(cfg))
    # Both runs start within group_window_s: one experiment, two channel blocks.
    ids = [c.collect_id for b in blocks for c in b.channels]
    assert ids == ["20261118_160000_l1_a1", "20261118_160030_l1_a1"]
    exp = sj.write_experiment(cfg, blocks[0], tmp_path / "out", only="20261118_160030_l1_a1")
    assert sorted(p.name for p in exp.glob("*.sc8")) == ["20261118_160030_l1_a1.sc8"]


def test_radio_time_going_back_inside_a_file_stops_the_join(tmp_path):
    cfg = sj.load_source("test", write_source(tmp_path))
    segment(tmp_path, "L1", "A1", "160000", [10.0, 10.001, 5.0])
    block = sj.find_blocks(cfg, sj.scan_files(cfg))[0]
    with pytest.raises(sj.SegmentError, match="goes back"):
        sj.plan_gaps(cfg, block.channels[0])


@pytest.mark.parametrize("part", [4, 12, 20])
def test_run_end_drops_the_part_record_and_the_samples_with_no_record(tmp_path, part):
    """As in RRF2: the last file of a stopped run has a part record and extra samples."""
    cfg = sj.load_source("test", write_source(tmp_path))
    segment(tmp_path, "L1", "A1", "160000", ms(10.0, 4), fill=1)
    segment(tmp_path, "L1", "A1", "160100", ms(10.004, 3), fill=2, part=part, extra_bytes=21)
    files = sj.scan_files(cfg)
    assert sorted(f.part_record_bytes for f in files) == [0, part]
    block = sj.find_blocks(cfg, files)[0]
    exp = sj.write_experiment(cfg, block, tmp_path / "out", only=block.channels[0].collect_id)
    data = np.fromfile(exp / f"{block.channels[0].collect_id}.sc8", dtype=np.int8)
    per_ms = SAMPLES_PER_RECORD * 2
    np.testing.assert_array_equal(data, np.concatenate([np.full(4 * per_ms, 1), np.full(3 * per_ms, 2)]))
    manifest = json.loads((exp / "manifest.json").read_text(encoding="utf-8"))[0]
    assert manifest["dropped_at_run_end"][0]["data_bytes"] == 21
    assert manifest["dropped_at_run_end"][0]["index_bytes"] == part
    assert manifest["gaps"] == []


def test_run_end_drops_whole_records_that_the_index_does_not_have(tmp_path):
    """As on 2026-12-15 (D-132): the last data file is longer than its index, with no part record."""
    cfg = sj.load_source("test", write_source(tmp_path))
    per_ms = SAMPLES_PER_RECORD * 2
    segment(tmp_path, "L1", "A1", "160000", ms(10.0, 4), fill=1)
    segment(tmp_path, "L1", "A1", "160100", ms(10.004, 3), fill=2, extra_bytes=2 * per_ms)
    block = sj.find_blocks(cfg, sj.scan_files(cfg))[0]
    exp = sj.write_experiment(cfg, block, tmp_path / "out", only=block.channels[0].collect_id)
    data = np.fromfile(exp / f"{block.channels[0].collect_id}.sc8", dtype=np.int8)
    np.testing.assert_array_equal(data, np.concatenate([np.full(4 * per_ms, 1), np.full(3 * per_ms, 2)]))
    manifest = json.loads((exp / "manifest.json").read_text(encoding="utf-8"))[0]
    [dropped] = manifest["dropped_at_run_end"]
    assert dropped["data_bytes"] == 2 * per_ms and dropped["index_bytes"] == 0


def test_extra_samples_in_the_middle_of_a_run_still_stop_the_join(tmp_path):
    """Only the last file of a run may hold samples with no index record."""
    cfg = sj.load_source("test", write_source(tmp_path))
    segment(tmp_path, "L1", "A1", "160000", ms(10.0, 4), extra_bytes=8)
    segment(tmp_path, "L1", "A1", "160100", ms(10.004, 3))
    block = sj.find_blocks(cfg, sj.scan_files(cfg))[0]
    with pytest.raises(sj.SegmentError, match="bytes"):
        sj.plan_gaps(cfg, block.channels[0])


def test_short_data_file_at_a_run_end_still_stops_the_join(tmp_path):
    cfg = sj.load_source("test", write_source(tmp_path))
    segment(tmp_path, "L1", "A1", "160000", ms(10.0, 4), part=4, extra_bytes=-3)
    block = sj.find_blocks(cfg, sj.scan_files(cfg))[0]
    with pytest.raises(sj.SegmentError, match="bytes"):
        sj.plan_gaps(cfg, block.channels[0])


def test_metadata_is_readable_by_the_catalog(source, tmp_path):
    from utils import catalog

    block = sj.find_blocks(source, sj.scan_files(source))[0]
    sj.write_experiment(source, block, tmp_path / "out", only="20261118_160000_l2_a1")
    channels = catalog.list_channels(tmp_path / "out")
    assert len(channels) == 1
    assert channels[0].experiment_index == 0 and channels[0].channel_index == 0


def test_task_finds_its_block_by_collect_id(source):
    _block, channel = find_channel_block(source, "20261118_160300_l1_a1")
    assert len(channel.files) == 1
    with pytest.raises(sj.SegmentError, match="no channel block"):
        find_channel_block(source, "20261118_170000_l1_a1")


# ---------------------------------------------------------------- batch job kind

def write_batch(tmp_path: Path, job: dict) -> Path:
    path = tmp_path / "batch.yml"
    path.write_text(yaml.safe_dump({
        "batch_name": "seg",
        "defaults": {"job_timeout_s": 60, "cell_timeout_s": 30, "retries": 0, "min_free_gb": 5},
        "jobs": [{"name": "rrf2", "kind": "segmented", "source": "rrf2", **job}],
    }), encoding="utf-8")
    return path


def test_segmented_job_expands_to_one_task_per_channel_block(tmp_path):
    cfg = load_batch(write_batch(tmp_path, {"dates": ["20261118"], "bands": ["L1"], "signals": ["GpsL1CA"]}))
    job = cfg.jobs[0]
    assert job.notebooks == ("00", "01", "02") and job.dates == ("20261118",)
    tasks = expand(cfg, catalog=None, segments=lambda j: ["20261118_160000_l1_a1", "20261118_170000_l1_a1"])
    assert [t.task_id for t in tasks] == ["rrf2.20261118_160000_l1_a1", "rrf2.20261118_170000_l1_a1"]
    cmd = build_command(tasks[0], cfg, None, "py", tmp_path)
    assert cmd == ["py", "-m", "batch.segmented_task", "--source", "rrf2",
                   "--collect-id", "20261118_160000_l1_a1", "--notebooks", "00,01,02",
                   "--min-free-gb", "5", "--cell-timeout-s", "30", "--signals", "GpsL1CA"]


def test_segmented_job_with_no_block_cannot_run(tmp_path):
    cfg = load_batch(write_batch(tmp_path, {}))
    tasks = expand(cfg, catalog=None, segments=lambda j: [])
    assert tasks[0].error and "no channel block" in tasks[0].error


@pytest.mark.parametrize("job, text", [
    ({"notebooks": ["03"]}, "notebooks"),
    ({"dates": ["2026-11-18"]}, "dates"),
    ({"experiment": "x"}, "experiment"),
])
def test_bad_segmented_job_is_refused(tmp_path, job, text):
    with pytest.raises(BatchConfigError, match=text):
        load_batch(write_batch(tmp_path, job))


def test_runner_removes_a_left_tmp_folder(tmp_path):
    cfg = load_batch(write_batch(tmp_path, {}))
    task = expand(cfg, catalog=None, segments=lambda j: ["20261118_160000_l1_a1"])[0]
    left = tmp_dir_for(tmp_path, sj.load_source("rrf2").tmp_subdir, task.segment)
    (left / "exp").mkdir(parents=True)
    (left / "exp" / "big.sc8").write_bytes(b"\0" * 10)
    remove_segment_tmp(task, tmp_path)
    assert not left.exists()


def test_task_joins_runs_and_deletes(source, tmp_path, monkeypatch):
    """The task makes the join, starts pipeline_gui on experiment 0, channel 0, then deletes the join."""
    import batch.segmented_task as st

    seen = {}

    class FakeProcess:
        def __init__(self, cmd, cwd):
            collects = Path(cmd[cmd.index("--collects") + 1])
            seen["cmd"] = cmd
            seen["files"] = sorted(p.name for p in collects.rglob("*") if p.is_file())

        def wait(self):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(st.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(st.sj, "DEFAULT_CONFIG", tmp_path / "segment_sources.yml")
    code = st.main(["--source", "test", "--collect-id", "20261118_160000_l1_a1",
                    "--config", str(tmp_path / "segment_sources.yml"), "--outputs", str(tmp_path / "outputs"),
                    "--cell-timeout-s", "86400", "--", "--track-duration-s", "1"])
    assert code == 0
    assert seen["cmd"][seen["cmd"].index("--cell-timeout-s") + 1] == "86400"
    assert seen["files"] == ["20261118_160000_l1_a1.sc8", "manifest.json", "metadata.yml"]
    assert seen["cmd"][-2:] == ["--track-duration-s", "1"]
    assert "--experiment" in seen["cmd"] and seen["cmd"][seen["cmd"].index("--channel") + 1] == "0"
    assert not tmp_dir_for(tmp_path / "outputs", "tmp_join", "20261118_160000_l1_a1").exists()
