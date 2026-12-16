"""
Raw power, peaks and pulses of segment recordings against UTC time (D-129).

Why: an emitter on the aircraft that switches on or off (for example the
forward weather radar, tested on 2026-11-19 between about 15:36 and 15:46 UTC)
need not change the C/N0 of the tracked satellites.  It can still change the
raw samples: the mean power (a step in the noise floor), short pulses far above
the noise (radar pulses or their spurious emissions), or samples at the ADC
limit.  This module reads the raw segment files of a source in
`configs/segment_sources.yml` directly, with no join (D-119), so it can also
look at minutes that are not in a joined block.  It only reads the source.

For each 1 ms index record it finds:
- the mean power of the samples (dB re 1 ADC step squared);
- the ratio of the largest sample power to the mean power;
- the pulse samples: power above the mean by a factor that Gaussian noise
  passes with the probability `pulse_probability`;
- the samples whose I or Q is at the ADC limit.

The time of a record is its radio (UHD) time plus the median offset to the
computer (UTC) time of its file.  Why: the computer time of each record has
jitter of the USB transfer; the radio time is exact.  So the times between
pulses are exact, and UTC is as good as the computer clock (not
GNSS-disciplined, D-119).

The settings are in `configs/power_timeline.yml`.

Command line:
    python -m utils.power_timeline --source rrf2 \\
        --start 2026-11-19T15:25:00 --end 2026-11-19T16:06:00 --name radar_1119 \\
        --mark 2026-11-19T15:36:00 2026-11-19T15:46:00
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import yaml

from .segment_join import DEFAULT_CONFIG as SOURCES_CONFIG
from .segment_join import SegmentError, SegmentFile, SourceConfig, load_source, scan_files

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "configs" / "power_timeline.yml"


class TimelineError(ValueError):
    """The config, the arguments or the source files are not usable."""


@dataclass(frozen=True)
class TimelineConfig:
    """The settings of `configs/power_timeline.yml`."""

    bin_s: float
    pulse_probability: float
    pulse_merge_s: float
    max_pulses_saved: int
    rail_abs: int
    chunk_records: int
    interval_max_ms: float
    interval_bin_ms: float
    out_subdir: str

    @property
    def pulse_factor(self) -> float:
        """Power factor above the mean that complex Gaussian noise passes with
        probability `pulse_probability`: its power is exponential, P(p > k m) = e^-k."""
        return -math.log(self.pulse_probability)


def load_config(path: Path = DEFAULT_CONFIG) -> TimelineConfig:
    """Read and check the config.  A bad or missing value stops with its name."""
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise TimelineError(f"cannot read the config {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise TimelineError(f"{path}: the config must be a mapping.")

    def number(key: str, kind=float, low: float | None = None, high: float | None = None):
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TimelineError(f"{path}: '{key}' must be a number, got {value!r}.")
        if kind is int and value != int(value):
            raise TimelineError(f"{path}: '{key}' must be a whole number, got {value!r}.")
        if (low is not None and value <= low) or (high is not None and value >= high):
            raise TimelineError(f"{path}: '{key}' = {value} is out of range ({low}, {high}).")
        return kind(value)

    out_subdir = raw.get("out_subdir")
    if not isinstance(out_subdir, str) or not out_subdir.strip():
        raise TimelineError(f"{path}: 'out_subdir' must be a folder name.")
    cfg = TimelineConfig(
        bin_s=number("bin_s", low=0.0),
        pulse_probability=number("pulse_probability", low=0.0, high=1.0),
        pulse_merge_s=number("pulse_merge_s", low=0.0),
        max_pulses_saved=number("max_pulses_saved", int, low=0),
        rail_abs=number("rail_abs", int, low=0, high=129),
        chunk_records=number("chunk_records", int, low=0),
        interval_max_ms=number("interval_max_ms", low=0.0),
        interval_bin_ms=number("interval_bin_ms", low=0.0),
        out_subdir=out_subdir,
    )
    if cfg.interval_bin_ms >= cfg.interval_max_ms:
        raise TimelineError(f"{path}: 'interval_bin_ms' must be less than 'interval_max_ms'.")
    return cfg


# ------------------------------------------------------------------ analysis

@dataclass
class ChannelTimeline:
    """The timeline of one band and antenna over the time window."""

    band: str
    antenna: str
    samp_rate_hz: float
    start_unix: float
    bin_s: float
    num_bins: int
    files: list[str] = field(default_factory=list)
    records: np.ndarray = field(init=False)
    power_sum: np.ndarray = field(init=False)
    peak_ratio_max: np.ndarray = field(init=False)
    pulse_samples: np.ndarray = field(init=False)
    pulses: np.ndarray = field(init=False)
    rail_samples: np.ndarray = field(init=False)
    flagged: np.ndarray = field(init=False)
    pulse_times_unix: list[np.ndarray] = field(default_factory=list)
    pulses_saved: int = 0
    pulses_total: int = 0

    def __post_init__(self) -> None:
        n = self.num_bins
        self.records = np.zeros(n, np.int64)
        self.power_sum = np.zeros(n)
        self.peak_ratio_max = np.zeros(n)
        self.pulse_samples = np.zeros(n, np.int64)
        self.pulses = np.zeros(n, np.int64)
        self.rail_samples = np.zeros(n, np.int64)
        self.flagged = np.zeros(n, np.int64)

    @property
    def label(self) -> str:
        return f"{self.band.lower()}_{self.antenna.lower()}"

    @property
    def time_unix(self) -> np.ndarray:
        """The start of each bin (Unix seconds, UTC)."""
        return self.start_unix + np.arange(self.num_bins) * self.bin_s

    def columns(self, record_s: float) -> dict[str, np.ndarray]:
        """The per-bin results, NaN where the bin has no record."""
        have = self.records > 0
        n = np.where(have, self.records, 1)
        samples = n * round(self.samp_rate_hz * record_s)
        with np.errstate(divide="ignore", invalid="ignore"):
            power_db = np.where(have, 10 * np.log10(self.power_sum / n), np.nan)
            peak_db = np.where(have, 10 * np.log10(self.peak_ratio_max), np.nan)
        seconds = n * record_s
        return {
            "time_unix": self.time_unix,
            "records": self.records.astype(float),
            "power_db": power_db,
            "peak_to_mean_db": peak_db,
            "pulses_per_s": np.where(have, self.pulses / seconds, np.nan),
            "pulse_samples_per_s": np.where(have, self.pulse_samples / seconds, np.nan),
            "rail_fraction": np.where(have, self.rail_samples / samples, np.nan),
            "flagged_records": np.where(have, self.flagged, np.nan),
        }

    def pulse_times(self) -> np.ndarray:
        return np.concatenate(self.pulse_times_unix) if self.pulse_times_unix else np.zeros(0)


def _utc(text: str) -> datetime:
    """An ISO time; a time with no zone is UTC."""
    try:
        t = datetime.fromisoformat(text)
    except ValueError as exc:
        raise TimelineError(f"not an ISO time: {text!r}") from exc
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)


def select_files(files: list[SegmentFile], start: datetime, end: datetime,
                 bands: set[str] | None, antennas: set[str] | None,
                 segment_s: float = 60.0) -> list[SegmentFile]:
    """
    The non-empty segments that can hold samples in [start, end).

    The file name has the computer time of the start of the segment; a segment
    holds at most about `segment_s` of samples.  So a file that starts up to
    `segment_s` before `start` can still have samples in the window.
    """
    keep = []
    for f in files:
        if f.records == 0:
            continue
        if bands and f.band.upper() not in bands:
            continue
        if antennas and f.antenna.upper() not in antennas:
            continue
        t = f.name_time.timestamp()
        if start.timestamp() - segment_s - 1.0 <= t < end.timestamp():
            keep.append(f)
    return sorted(keep, key=lambda f: (f.band, f.antenna, f.name_time))


def analyse_file(tl: ChannelTimeline, src: SourceConfig, f: SegmentFile, cfg: TimelineConfig,
                 end_unix: float) -> None:
    """Add the records of one segment file that are in the window to `tl`."""
    rec = np.fromfile(f.index_path, dtype=src.record_dtype(), count=f.records)
    radio = rec[f"f{src.device_time_field}"].astype(np.float64)
    host = rec[f"f{src.host_time_field}"].astype(np.float64)
    flags = rec[f"f{src.flag_field}"] != 0
    good = ~flags
    if not good.any():
        return
    # UTC of a record = radio time + one offset for the file (see the module text).
    offset = float(np.median(host[good] - radio[good]))
    utc = radio + offset
    utc[flags] = host[flags]  # flagged records have wrong radio times (D-119)

    spr = round(f.samp_rate_hz * src.record_duration_s)
    bytes_per_record = spr * src.bytes_per_sample
    if f.data_path.stat().st_size < f.records * bytes_per_record:
        raise TimelineError(f"{f.data_path}: shorter than its {f.records} index records.")
    in_window = np.flatnonzero((utc >= tl.start_unix) & (utc < end_unix))
    if len(in_window) == 0:
        return
    tl.files.append(f.data_path.name)
    factor = cfg.pulse_factor
    last_pulse = -np.inf
    # Read runs of records that follow each other in the file, in chunks.
    first, last = int(in_window[0]), int(in_window[-1]) + 1
    for a in range(first, last, cfg.chunk_records):
        b = min(a + cfg.chunk_records, last)
        n = b - a
        raw = np.fromfile(f.data_path, dtype=np.int8, count=n * spr * 2, offset=a * bytes_per_record)
        iq = raw.reshape(n, spr, 2).astype(np.float32)
        p = iq[..., 0] ** 2 + iq[..., 1] ** 2
        mean = p.mean(axis=1)
        mean_safe = np.where(mean > 0, mean, 1.0)
        peak_ratio = p.max(axis=1) / mean_safe
        over = p > factor * mean_safe[:, None]
        rail = (np.abs(raw.reshape(n, spr, 2).astype(np.int16)) >= cfg.rail_abs).any(axis=2).sum(axis=1)

        t = utc[a:b]
        ok = (t >= tl.start_unix) & (t < end_unix) & (mean > 0)
        idx = np.floor((t - tl.start_unix) / tl.bin_s).astype(np.int64)
        idx = np.clip(idx, 0, tl.num_bins - 1)
        np.add.at(tl.records, idx[ok], 1)
        np.add.at(tl.power_sum, idx[ok], mean[ok])
        np.maximum.at(tl.peak_ratio_max, idx[ok], peak_ratio[ok])
        np.add.at(tl.pulse_samples, idx[ok], over.sum(axis=1)[ok])
        np.add.at(tl.rail_samples, idx[ok], rail[ok])
        np.add.at(tl.flagged, idx[flags[a:b] & ok], 1)

        # Pulses: pulse samples nearer than pulse_merge_s are one pulse.
        rows, cols = np.nonzero(over & ok[:, None])
        if len(rows) == 0:
            continue
        times = t[rows] + cols / f.samp_rate_hz
        times.sort()
        starts = np.flatnonzero(np.diff(times, prepend=last_pulse) > cfg.pulse_merge_s)
        last_pulse = times[-1]
        pulse_t = times[starts]
        pidx = np.clip(np.floor((pulse_t - tl.start_unix) / tl.bin_s).astype(np.int64), 0, tl.num_bins - 1)
        np.add.at(tl.pulses, pidx, 1)
        tl.pulses_total += len(pulse_t)
        room = cfg.max_pulses_saved - tl.pulses_saved
        if room > 0:
            tl.pulse_times_unix.append(pulse_t[:room])
            tl.pulses_saved += min(room, len(pulse_t))


def analyse(src: SourceConfig, files: list[SegmentFile], start: datetime, end: datetime,
            cfg: TimelineConfig) -> list[ChannelTimeline]:
    """One timeline for each band and antenna in `files`."""
    if end <= start:
        raise TimelineError("the end time must be after the start time.")
    num_bins = math.ceil((end - start).total_seconds() / cfg.bin_s)
    out: dict[tuple[str, str], ChannelTimeline] = {}
    for f in files:
        key = (f.band, f.antenna)
        if key not in out:
            out[key] = ChannelTimeline(f.band, f.antenna, f.samp_rate_hz, start.timestamp(), cfg.bin_s, num_bins)
        elif out[key].samp_rate_hz != f.samp_rate_hz:
            raise TimelineError(f"{f.data_path}: sample rate changes in the window; use a shorter window.")
        analyse_file(out[key], src, f, cfg, end.timestamp())
        print(f"  {f.data_path.name}: done", flush=True)
    return [tl for tl in out.values() if tl.files]


def pulse_intervals_ms(times_unix: np.ndarray, max_ms: float) -> np.ndarray:
    """Times between successive pulses [ms], up to `max_ms`."""
    d = np.diff(np.sort(times_unix)) * 1e3
    return d[(d > 0) & (d <= max_ms)]


# ------------------------------------------------------------------ outputs

def _plot(out_dir: Path, timelines: list[ChannelTimeline], cfg: TimelineConfig, record_s: float,
          marks: list[tuple[datetime, datetime]], title: str) -> list[Path]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    paths = []
    panels = [("power_db", "Mean power [dB]"), ("peak_to_mean_db", "Peak / mean [dB]"),
              ("pulses_per_s", "Pulses [1/s]"), ("rail_fraction", "At ADC limit [-]")]
    fig, axes = plt.subplots(len(panels), 1, figsize=(13, 2.4 * len(panels)), sharex=True)
    for tl in timelines:
        cols = tl.columns(record_s)
        t = np.array([datetime.fromtimestamp(x, UTC) for x in cols["time_unix"]])
        for ax, (key, _) in zip(axes, panels, strict=True):
            ax.plot(t, cols[key], lw=0.6, label=f"{tl.band} {tl.antenna}")
    for ax, (_key, label) in zip(axes, panels, strict=True):
        for a, b in marks:
            ax.axvspan(a, b, color="orange", alpha=0.15)
        ax.set_ylabel(label)
        ax.grid(alpha=0.3)
    axes[2].set_yscale("symlog", linthresh=10)
    axes[3].set_yscale("symlog", linthresh=1e-6)
    axes[2].set_ylim(bottom=0)
    axes[3].set_ylim(bottom=0)
    axes[0].legend(fontsize=8, ncol=4, loc="upper left")
    axes[0].set_title(f"{title}: raw samples, {cfg.bin_s:g} s points (pulse: power > "
                      f"{10 * math.log10(cfg.pulse_factor):.1f} dB over its 1 ms mean)", fontsize=10)
    loc = mdates.AutoDateLocator()
    axes[-1].xaxis.set_major_locator(loc)
    axes[-1].xaxis.set_major_formatter(mdates.ConciseDateFormatter(loc))
    axes[-1].set_xlabel("UTC (computer clock)" + ("; orange: marked window" if marks else ""))
    fig.tight_layout()
    paths.append(out_dir / "timeline.png")
    fig.savefig(paths[-1], dpi=130)
    plt.close(fig)

    fig, axes = plt.subplots(len(timelines), 1, figsize=(11, 2.2 * len(timelines)), squeeze=False)
    edges = np.arange(0.0, cfg.interval_max_ms + cfg.interval_bin_ms, cfg.interval_bin_ms)
    for ax, tl in zip(axes[:, 0], timelines, strict=True):
        d = pulse_intervals_ms(tl.pulse_times(), cfg.interval_max_ms)
        ax.hist(d, bins=edges, color="#1f5fbf")
        ax.set_ylabel("Count")
        ax.set_title(f"{tl.band} {tl.antenna}: time between pulses ({tl.pulses_total} pulses, "
                     f"{tl.pulses_saved} used)", fontsize=9)
        ax.grid(alpha=0.3)
    axes[-1, 0].set_xlabel("Time between successive pulses [ms]")
    fig.tight_layout()
    paths.append(out_dir / "pulse_intervals.png")
    fig.savefig(paths[-1], dpi=130)
    plt.close(fig)
    return paths


def write_outputs(out_dir: Path, timelines: list[ChannelTimeline], cfg: TimelineConfig,
                  record_s: float, start: datetime, end: datetime,
                  marks: list[tuple[datetime, datetime]], title: str) -> Path:
    """Write a CSV and an .npz for each channel, the figures and summary.json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = {"title": title, "start_utc": start.isoformat(), "end_utc": end.isoformat(),
               "config": cfg.__dict__, "pulse_factor": cfg.pulse_factor,
               "marks": [[a.isoformat(), b.isoformat()] for a, b in marks], "channels": []}
    for tl in timelines:
        cols = tl.columns(record_s)
        names = list(cols)
        np.savetxt(out_dir / f"{tl.label}.csv", np.column_stack([cols[k] for k in names]),
                   delimiter=",", header=",".join(names), comments="", fmt="%.6f")
        np.savez_compressed(out_dir / f"{tl.label}.npz", pulse_times_unix=tl.pulse_times(), **cols)
        summary["channels"].append({
            "band": tl.band, "antenna": tl.antenna, "samp_rate_hz": tl.samp_rate_hz,
            "records": int(tl.records.sum()), "pulses": tl.pulses_total, "pulses_saved": tl.pulses_saved,
            "files": tl.files})
    if timelines:
        _plot(out_dir, timelines, cfg, record_s, marks, title)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return out_dir


# ------------------------------------------------------------------ command line

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m utils.power_timeline", description=__doc__.split("\n\n")[0])
    parser.add_argument("--source", required=True, help="Source name in configs/segment_sources.yml")
    parser.add_argument("--start", required=True, help="UTC start, ISO (2026-11-19T15:25:00)")
    parser.add_argument("--end", required=True, help="UTC end, ISO")
    parser.add_argument("--name", required=True, help="Name of the output folder")
    parser.add_argument("--bands", nargs="*", help="Bands to read (default: all), for example L1 L2")
    parser.add_argument("--antennas", nargs="*", help="Antennas to read (default: all), for example A1")
    parser.add_argument("--mark", nargs=2, action="append", default=[], metavar=("START", "END"),
                        help="UTC window to shade in the figure (repeat for more)")
    parser.add_argument("--out", type=Path, help="Output folder (default: <OUTPUTS_PATH>/<out_subdir>/<name>_<UTC>)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--sources-config", type=Path, default=SOURCES_CONFIG)
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
        src = load_source(args.source, args.sources_config)
        start, end = _utc(args.start), _utc(args.end)
        marks = [(_utc(a), _utc(b)) for a, b in args.mark]
        bands = {b.upper() for b in args.bands} if args.bands else None
        antennas = {a.upper() for a in args.antennas} if args.antennas else None
        files = select_files(scan_files(src), start, end, bands, antennas)
        if not files:
            raise TimelineError("no non-empty segment file in the window.")
        print(f"{len(files)} segment file(s) to read.", flush=True)
        timelines = analyse(src, files, start, end, cfg)
        out = args.out
        if out is None:
            from utils import environment_variables

            stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
            out = Path(environment_variables.get_outputs_path()).expanduser() / cfg.out_subdir / f"{args.name}_{stamp}"
        write_outputs(out, timelines, cfg, src.record_duration_s, start, end, marks, args.name)
    except (TimelineError, SegmentError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"Written: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
