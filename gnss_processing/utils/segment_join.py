"""
Find the logging blocks of a recording that is split into one-minute segment
files, and join one block of one channel into one .sc8 file (D-119).

Why: notebooks 00, 01 and 02 read one continuous file per channel, named by a
`metadata.yml`.  The RRF2 recorder writes one file per minute, with short gaps
between the files and an empty file for each minute it does not record.  This
module makes, for one block, the single file and the metadata.yml that the
notebooks expect.  The notebook code does not change.

How a gap is filled: each 1 ms index record carries the radio (UHD) time of its
samples.  Where the radio time jumps by more than one record, the join writes
zero samples for the exact missing time.  So every sample stays at its true
time, and tracking loses lock in the gap and re-acquires after it, as after a
USRP overflow (`utils/tracking_supervisor.py`).

The source files are only read.  The settings are in `configs/segment_sources.yml`.

Command line (read-only listing):
    python -m utils.segment_join list rrf2 --date 20261118
"""

from __future__ import annotations

import argparse
import json
import re
import struct
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "configs" / "segment_sources.yml"
COPY_CHUNK_BYTES = 64 * 1024 * 1024
"""Bytes copied in one step.  Large enough for speed, small enough for memory."""


class SegmentError(ValueError):
    """The segment files or the source config are not as expected."""


@dataclass(frozen=True)
class SourceConfig:
    """One source of `configs/segment_sources.yml`."""

    name: str
    root: Path
    band_dirs: dict[str, str]
    name_pattern: re.Pattern
    data_suffix: str
    index_suffix: str
    record_struct: str
    record_duration_s: float
    device_time_field: int
    host_time_field: int
    flag_field: int
    sample_format: dict
    gap_tolerance_s: float
    group_window_s: float
    tmp_subdir: str
    drop_flagged_records: bool

    @property
    def record_size(self) -> int:
        return struct.calcsize(self.record_struct)

    @property
    def bytes_per_sample(self) -> int:
        """Bytes of one complex sample (I and Q)."""
        per_part = int(self.sample_format["bit_depth"]) // 8
        return per_part * (2 if self.sample_format["is_complex"] else 1)

    def record_dtype(self) -> np.dtype:
        """A numpy dtype that reads the index records in one call."""
        codes = re.findall(r"[a-zA-Z]", self.record_struct)
        order = "<" if self.record_struct.startswith("<") else ">"
        return np.dtype([(f"f{i}", order + c) for i, c in enumerate(codes)])


def load_source(name: str, config_path: Path = DEFAULT_CONFIG) -> SourceConfig:
    """Read and check one source.  Stop with the name of a bad or missing key."""
    data = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    sources = (data or {}).get("sources") or {}
    if name not in sources:
        raise SegmentError(f"source '{name}' is not in {config_path} (sources: {sorted(sources)}).")
    s = sources[name]
    try:
        cfg = SourceConfig(
            name=name, root=Path(s["root"]), band_dirs=dict(s["band_dirs"]),
            name_pattern=re.compile(s["name_pattern"]), data_suffix=s["data_suffix"],
            index_suffix=s["index_suffix"], record_struct=s["record_struct"],
            record_duration_s=float(s["record_duration_s"]), device_time_field=int(s["device_time_field"]),
            host_time_field=int(s["host_time_field"]), flag_field=int(s["flag_field"]),
            sample_format=dict(s["sample_format"]), gap_tolerance_s=float(s["gap_tolerance_s"]),
            group_window_s=float(s["group_window_s"]), tmp_subdir=str(s["tmp_subdir"]),
            drop_flagged_records=s["drop_flagged_records"],
        )
    except KeyError as exc:
        raise SegmentError(f"source '{name}' in {config_path} has no key {exc}.") from exc
    if not isinstance(cfg.drop_flagged_records, bool):
        raise SegmentError(f"source '{name}': drop_flagged_records must be true or false, "
                           f"got {cfg.drop_flagged_records!r}.")
    for group in ("freq_mhz", "rate_msps", "antenna", "date", "time"):
        if group not in cfg.name_pattern.groupindex:
            raise SegmentError(f"source '{name}': name_pattern needs the named group '{group}'.")
    return cfg


# ------------------------------------------------------------------ scan

@dataclass(frozen=True)
class SegmentFile:
    """One segment: a data file and its index file."""

    data_path: Path
    index_path: Path
    band: str
    antenna: str
    center_freq_hz: float
    samp_rate_hz: float
    name_time: datetime
    """The time in the file name (computer clock, UTC)."""
    records: int
    """Whole index records in the file; 0 for an empty segment."""
    part_record_bytes: int = 0
    """Bytes of a record that was not finished at the end of the index.  More
    than 0 only in the last file of a recorder run that stopped in the middle of
    a minute; that file also has samples with no index record (D-119)."""
    first_radio_s: float | None = None
    last_radio_s: float | None = None
    """Radio time of the first and the last whole record (None when empty)."""


@dataclass
class ChannelBlock:
    """
    The non-empty segments of one band and antenna of one recorder run, between
    two empty segments.  A recorder restart (the radio time goes back) also ends it.
    """

    band: str
    antenna: str
    files: list[SegmentFile] = field(default_factory=list)

    @property
    def start(self) -> datetime:
        return self.files[0].name_time

    @property
    def end(self) -> datetime:
        return self.files[-1].name_time

    @property
    def collect_id(self) -> str:
        # Starts with YYYYMMDD_HHMMSS: some notebook steps take the date from it.
        return f"{self.start:%Y%m%d_%H%M%S}_{self.band.lower()}_{self.antenna.lower()}"


@dataclass
class Block:
    """The channel blocks that record at the same time: one temporary experiment."""

    source: str
    channels: list[ChannelBlock]

    @property
    def experiment(self) -> str:
        start = min(c.start for c in self.channels)
        return f"{self.source}_{start:%Y%m%d_%H%M%S}"


def scan_files(cfg: SourceConfig) -> list[SegmentFile]:
    """All segments of the source, from the file names and the index file sizes."""
    files = []
    for band, folder in cfg.band_dirs.items():
        directory = cfg.root / folder
        if not directory.is_dir():
            raise SegmentError(f"source '{cfg.name}': folder not found: {directory}")
        for index_path in sorted(directory.glob(f"*{cfg.index_suffix}")):
            stem = index_path.name[: -len(cfg.index_suffix)]
            m = cfg.name_pattern.match(stem)
            if m is None:
                continue  # not a segment file of this source
            size = index_path.stat().st_size
            records = size // cfg.record_size
            first_s = last_s = None
            if records:
                # Only the first and the last record: the scan must stay fast
                # for thousands of files.
                dtype = cfg.record_dtype()
                dev = f"f{cfg.device_time_field}"
                first_s = float(np.fromfile(index_path, dtype=dtype, count=1)[0][dev])
                last_s = float(np.fromfile(index_path, dtype=dtype, count=1,
                                           offset=(records - 1) * cfg.record_size)[0][dev])
            files.append(SegmentFile(
                data_path=index_path.with_name(stem + cfg.data_suffix), index_path=index_path,
                band=band, antenna=m["antenna"], center_freq_hz=float(m["freq_mhz"]) * 1e6,
                samp_rate_hz=float(m["rate_msps"]) * 1e6,
                name_time=datetime.strptime(m["date"] + m["time"], "%Y%m%d%H%M%S").replace(tzinfo=UTC),
                records=records, part_record_bytes=size % cfg.record_size,
                first_radio_s=first_s, last_radio_s=last_s,
            ))
    return files


def find_blocks(cfg: SourceConfig, files: list[SegmentFile], dates: set[str] | None = None) -> list[Block]:
    """
    Group the segments into blocks.

    A channel block ends at an empty segment (the logger was not recording that
    minute), and at a recorder restart: the radio time of a file starts before
    the end of the file before it.  Why a restart ends the block: the radio
    clock starts again, so the gap to the new run is not known in radio time
    (D-119, decided by the user).

    Channel blocks of different bands and antennas that start within
    `group_window_s` of each other form one block (one temporary experiment
    name for the channels of the same recorder start).  `dates` (YYYYMMDD) keeps
    only blocks that start on them.
    """
    by_channel: dict[tuple[str, str], list[SegmentFile]] = {}
    for f in files:
        by_channel.setdefault((f.band, f.antenna), []).append(f)
    channel_blocks: list[ChannelBlock] = []
    for (band, antenna), items in sorted(by_channel.items()):
        current: ChannelBlock | None = None
        for f in sorted(items, key=lambda f: f.name_time):
            if f.records == 0:
                current = None
                continue
            restart = (current is not None and f.first_radio_s is not None
                       and current.files[-1].last_radio_s is not None
                       and f.first_radio_s < current.files[-1].last_radio_s)
            if current is None or restart:
                current = ChannelBlock(band, antenna)
                channel_blocks.append(current)
            current.files.append(f)

    blocks: list[Block] = []
    for cb in sorted(channel_blocks, key=lambda c: c.start):
        last = blocks[-1] if blocks else None
        if last and (cb.start - last.channels[0].start).total_seconds() <= cfg.group_window_s:
            last.channels.append(cb)
        else:
            blocks.append(Block(cfg.name, [cb]))
    if dates:
        blocks = [b for b in blocks if min(c.start for c in b.channels).strftime("%Y%m%d") in dates]
    return blocks


# ------------------------------------------------------------------ join

def plan_gaps(cfg: SourceConfig, block: ChannelBlock) -> tuple[list[tuple[SegmentFile, int, int]], dict]:
    """
    Read every index record of the block, and return the copy plan and a summary.

    The plan lists `(file, first record, record count)` pieces with
    `zeros_before` gaps between them, encoded as `(None, zero_samples, 0)`
    items.  It checks that each data file holds exactly its records.

    Records with a non-zero flag (most likely the UHD rx error code; 8 is an
    overflow) are not written when `drop_flagged_records` is true.  At an RRF2
    overflow, the flagged records have wrong radio times (steps of 1.19, 0.41
    and 0.41 ms), and the next good record comes 22 to 68 ms later, exactly on
    a new time grid.  So the join drops the flagged records and fills zeros
    from the end of the last good record to the next good record.  Each good
    sample stays at its true radio time (D-119, decided by the user 2026-12-02).
    """
    dtype = cfg.record_dtype()
    dev, flag = f"f{cfg.device_time_field}", f"f{cfg.flag_field}"
    samples_per_record = round(block.files[0].samp_rate_hz * cfg.record_duration_s)
    bytes_per_record = samples_per_record * cfg.bytes_per_sample
    plan: list = []
    gaps = []
    flagged = 0
    dropped = []
    dropped_flagged = []
    prev_time = None
    for f in block.files:
        expected = f.records * bytes_per_record
        actual = f.data_path.stat().st_size if f.data_path.exists() else -1
        is_run_end = f is block.files[-1]
        if (f.part_record_bytes and actual >= expected) or (is_run_end and actual > expected):
            # The end of a recorder run.  The samples after the last whole index
            # record have no radio time, so the join drops them.  In RRF2 the run
            # stopped in the middle of a record (a part record, D-119).  In the
            # SeNSe UAV recording of 2026-12-15 the index stopped 196 whole
            # records before the data file did (D-132).  The user decided both.
            # A data file that is too long in the middle of a run still stops
            # the join: there the extra samples would move all later samples.
            dropped.append({"file": f.data_path.name, "data_bytes": actual - expected,
                            "index_bytes": f.part_record_bytes})
        elif actual != expected:
            raise SegmentError(f"{f.data_path}: {actual} bytes, but its index has {f.records} records "
                               f"({expected} bytes).")
        rec = np.fromfile(f.index_path, dtype=dtype)
        times = rec[dev].astype(np.float64)
        is_flagged = rec[flag] != 0
        flagged += int(np.count_nonzero(is_flagged))
        if cfg.drop_flagged_records:
            keep = np.flatnonzero(~is_flagged)
            # One manifest line for each run of flagged records that is dropped.
            bad = np.flatnonzero(is_flagged)
            if len(bad):
                cuts = np.flatnonzero(np.diff(bad) != 1) + 1
                for run in np.split(bad, cuts):
                    dropped_flagged.append({"file": f.data_path.name, "record": int(run[0]),
                                            "records": int(len(run))})
        else:
            keep = np.arange(len(times))
        if len(keep) == 0:
            continue
        # Pieces: runs of kept records that are next to each other in the file
        # and step by one record in radio time.
        kept_times = times[keep]
        steps = np.diff(kept_times) - cfg.record_duration_s
        breaks = np.flatnonzero((np.diff(keep) != 1) | (np.abs(steps) > cfg.gap_tolerance_s)) + 1
        for run in np.split(np.arange(len(keep)), breaks):
            a, last = int(keep[run[0]]), int(keep[run[-1]])
            if prev_time is not None:
                missing_s = times[a] - prev_time - cfg.record_duration_s
                if abs(missing_s) > cfg.gap_tolerance_s:
                    zeros = round(missing_s * f.samp_rate_hz)
                    if zeros < 0:
                        raise SegmentError(f"{f.index_path}: radio time goes back {-missing_s:.6f} s at "
                                           f"record {a}; the join cannot place these samples.")
                    plan.append((None, zeros, 0))
                    gaps.append({"at_file": f.data_path.name, "record": a, "gap_s": round(missing_s, 6)})
            plan.append((f, a, last + 1 - a))
            prev_time = times[last]
    if not any(item[0] is not None for item in plan):
        raise SegmentError(f"channel block {block.collect_id} has no record to write.")
    summary = {
        "samples_per_record": samples_per_record,
        "gaps": gaps,
        "gap_total_s": round(sum(g["gap_s"] for g in gaps), 6),
        "records_with_flag": flagged,
        "dropped_at_run_end": dropped,
        "dropped_flagged": dropped_flagged,
    }
    return plan, summary


def join_channel(cfg: SourceConfig, block: ChannelBlock, out_path: Path) -> dict:
    """Write the joined .sc8 of one channel block.  Return its manifest entry."""
    plan, summary = plan_gaps(cfg, block)
    bytes_per_record = summary["samples_per_record"] * cfg.bytes_per_sample
    written = 0
    zero_chunk = bytes(COPY_CHUNK_BYTES)
    with open(out_path, "wb") as out:
        for f, first, count in plan:
            if f is None:
                remaining = first * cfg.bytes_per_sample  # `first` holds the zero samples
                while remaining:
                    n = min(remaining, COPY_CHUNK_BYTES)
                    out.write(zero_chunk[:n])
                    remaining -= n
                written += first * cfg.bytes_per_sample
                continue
            with open(f.data_path, "rb") as src:
                src.seek(first * bytes_per_record)
                remaining = count * bytes_per_record
                while remaining:
                    chunk = src.read(min(remaining, COPY_CHUNK_BYTES))
                    if not chunk:
                        raise SegmentError(f"{f.data_path}: file ended early.")
                    out.write(chunk)
                    remaining -= len(chunk)
            written += count * bytes_per_record
    rate = block.files[0].samp_rate_hz
    return {
        "collect_id": block.collect_id,
        "band": block.band,
        "antenna": block.antenna,
        "source_files": [f.data_path.name for f in block.files],
        "duration_s": round(written / cfg.bytes_per_sample / rate, 6),
        "bytes": written,
        **summary,
    }


def write_experiment(cfg: SourceConfig, block: Block, out_root: Path,
                     only: str | None = None) -> Path:
    """
    Make `<out_root>/<experiment>/` with the joined files, metadata.yml and manifest.json.

    `only=<collect id>` joins one channel block; the batch joins one per task, so
    only one channel of data is on disk at a time.  The collect id, not the band
    and antenna, selects it: one block can hold two runs of the same channel.
    """
    channels = [c for c in block.channels if only is None or c.collect_id == only]
    if not channels:
        raise SegmentError(f"block {block.experiment} has no channel {only}.")
    exp_dir = out_root / block.experiment
    exp_dir.mkdir(parents=True, exist_ok=True)
    meta = {"description": f"Temporary join of {cfg.name} segments (utils/segment_join.py, D-119). "
                           "Delete after use; the source files stay as they are.",
            "band_configurations": {}, "channel_configurations": {}, "collections": {}}
    manifest = []
    for c in channels:
        f0 = c.files[0]
        meta["band_configurations"][c.band] = {"center_freq": f0.center_freq_hz, "inter_freq": 0.0}
        config_id = f"{cfg.name}_{c.band.lower()}_{f0.samp_rate_hz / 1e6:g}msps"
        meta["channel_configurations"][config_id] = {
            "samp_rate": f0.samp_rate_hz, "bands": [c.band], "sample_format": dict(cfg.sample_format)}
        filename = f"{c.collect_id}{cfg.data_suffix}"
        entry = join_channel(cfg, c, exp_dir / filename)
        manifest.append(entry)
        meta["collections"][c.collect_id] = {
            "channel_config": config_id, "filename": filename,
            "notes": (f"{cfg.name} {c.band} antenna {c.antenna}: {len(c.files)} segment(s) joined, "
                      f"{entry['duration_s']:.1f} s, {len(entry['gaps'])} gap(s) filled with zeros "
                      f"({entry['gap_total_s']:.3f} s). Start time from the computer clock in the file names."),
        }
    (exp_dir / "metadata.yml").write_text(yaml.safe_dump(meta, sort_keys=False), encoding="utf-8")
    (exp_dir / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return exp_dir


# ------------------------------------------------------------------ command line

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m utils.segment_join", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("list", "gaps"))
    parser.add_argument("source")
    parser.add_argument("--date", action="append", help="YYYYMMDD; repeatable")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args(argv)
    cfg = load_source(args.source, args.config)
    blocks = find_blocks(cfg, scan_files(cfg), set(args.date) if args.date else None)
    for block in blocks:
        print(f"{block.experiment}")
        for c in block.channels:
            minutes = sum(f.records for f in c.files) * cfg.record_duration_s / 60
            print(f"  {c.band} {c.antenna}  {len(c.files):3d} file(s)  {minutes:6.1f} min of samples  "
                  f"{c.start:%H:%M:%S} to {c.end:%H:%M:%S}")
            if args.action == "gaps":
                _plan, s = plan_gaps(cfg, c)
                big = max((g["gap_s"] for g in s["gaps"]), default=0.0)
                print(f"      gaps {len(s['gaps'])}, total {s['gap_total_s']:.3f} s, largest {big:.3f} s, "
                      f"records with flag != 0: {s['records_with_flag']}"
                      + (" (dropped)" if cfg.drop_flagged_records and s["records_with_flag"] else ""))
                for d in s["dropped_flagged"]:
                    print(f"      flagged {d['file']}: dropped {d['records']} record(s) from record "
                          f"{d['record']}")
                for d in s["dropped_at_run_end"]:
                    print(f"      run end {d['file']}: dropped {d['data_bytes']} bytes of samples "
                          f"with no index record")
    print(f"{len(blocks)} block(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
