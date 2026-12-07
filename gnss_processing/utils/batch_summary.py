"""
One short report for many collects: what was tracked, where, and how well (D-127).

Why: a batch (for example `rrf2_all`, 24 L1 and 24 L2 tasks) leaves one report
folder and one set of tracking files for each collect.  A failed task in the
batch status does not say which signal failed, and nobody reads 48 report PDFs.
This module reads those outputs and makes one PDF with:

1. a summary page: the result of each signal on each antenna, in counts;
2. a timeline of the collects with one lane for each antenna and signal, coloured
   by the result, with the number of tracked satellites on each bar;
3. a matrix with the same results as numbers (satellites, fix residual RMS);
4. a map of the rover track of all blocks (the whole flight);
5. for each collect block: the C/N0 of each satellite over the whole block (one
   column for each antenna, one row for each signal), and the rover track of
   every signal and antenna: horizontal track, height, ground speed and the
   post-fit residual RMS of each epoch (D-128).

It reads only `reports/`, `tracking/` and `navigation/` of an outputs folder, so
it runs the same on the server and on the PC copy that `utils.server_sync` makes.  It does
not read the batch logs: those stay on the server.

Where each fact comes from:
- the result of a notebook: the executed notebook in the newest report folder of
  the collect (`reports/<experiment>/<run>/notebooks/01_GalE1.ipynb`).  A cell
  with an error output is a failed notebook.
- the fix: the text that notebook 02 prints ("epochs solved", "residual RMS").
- the tracked satellites and their C/N0: the tracking file of notebook 01.
- the rover track: the per-epoch fixes that notebook 02 saves (`utils.solution_io`).
  A run of notebook 02 from before D-128 saved none; its block has no rover page.

The settings are in `configs/batch_summary.yml`.  Command line:
    python -m utils.batch_summary --experiments "rrf2_*" --name rrf2_all
    python -m utils.batch_summary --outputs D:/01_Data/outputs/sense-process1 --experiments "rrf2_*"
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "configs" / "batch_summary.yml"
STATUSES = ("fix", "tracked", "no_signal", "not_run")
"""The results, best first.  The config gives each one a colour."""
STATUS_TEXT = {
    "fix": "position fix",
    "tracked": "tracked, no fix",
    "no_signal": "no satellite tracked",
    "not_run": "not run",
}
MIN_SATS_FOR_RMS = 5
"""Satellites an epoch needs for its residual RMS to count: one more than the four
unknowns of a fix.  A fact of the solve, not a setting."""
COLLECT_ID = re.compile(
    r"^(?P<date>\d{8})_(?P<time>\d{6})_(?P<band>[a-z0-9]+)_(?P<antenna>[a-z0-9]+)(?:_\d+s)?$")
"""Collect ids of segment joins (D-119), <UTC date>_<UTC time>_<band>_<antenna>, and
of single recordings with their length at the end (20261110_191853_l1_a1_424s)."""
TRACK_FILE_SPAN = re.compile(r"_(\d+)-(\d+)s\.h5$")


class SummaryError(ValueError):
    """The config is bad, or the outputs folder has nothing to report."""


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SignalSpec:
    """One signal row of the config."""

    id: str
    notebook: str
    label: str
    band: str
    color: str
    """Line colour of the signal on the rover pages."""


@dataclass(frozen=True)
class SummaryConfig:
    """`configs/batch_summary.yml`, checked."""

    signals: tuple[SignalSpec, ...]
    antennas: tuple[str, ...]
    min_channel_s: float
    cn0_range_dbhz: tuple[float, float]
    session_gap_min: float
    status_colors: dict[str, str]
    max_residual_rms_m: float
    """A rover epoch with a larger post-fit residual RMS is left off the track."""
    speed_window_s: float
    """The ground speed is the distance over this window, divided by its length."""
    reference_signal: str
    """The signal whose A1 track is drawn on the flight overview page."""
    imagery_enabled: bool = False
    """Draw satellite imagery under the rover maps (`utils.basemap`, D-128)."""
    imagery_pixels: int = 1200
    """About this many image pixels across the larger side of a map."""


def load_config(path: Path = DEFAULT_CONFIG) -> SummaryConfig:
    """Read and check the config.  A bad value stops with a message that names it."""
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise SummaryError(f"cannot read the config {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise SummaryError(f"{path}: the config must be a mapping.")

    signals = raw.get("signals")
    if not isinstance(signals, list) or not signals:
        raise SummaryError(f"{path}: 'signals' must be a non-empty list.")
    specs = []
    for i, s in enumerate(signals):
        if not isinstance(s, dict) or not all(isinstance(s.get(k), str) and s.get(k)
                                              for k in ("id", "notebook", "label", "band", "color")):
            raise SummaryError(f"{path}: signals[{i}] needs the text keys id, notebook, label, band, color.")
        specs.append(SignalSpec(s["id"], s["notebook"], s["label"], s["band"].lower(), s["color"]))
    if len({s.id for s in specs}) != len(specs):
        raise SummaryError(f"{path}: two signals have the same id.")

    antennas = raw.get("antennas")
    if not isinstance(antennas, list) or not antennas or not all(isinstance(a, str) for a in antennas):
        raise SummaryError(f"{path}: 'antennas' must be a non-empty list of names.")

    min_channel_s = raw.get("min_channel_s")
    if isinstance(min_channel_s, bool) or not isinstance(min_channel_s, (int, float)) or min_channel_s < 0:
        raise SummaryError(f"{path}: 'min_channel_s' must be a number of seconds, 0 or more.")

    cn0 = raw.get("cn0_range_dbhz")
    if (not isinstance(cn0, list) or len(cn0) != 2
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in cn0)
            or cn0[0] >= cn0[1]):
        raise SummaryError(f"{path}: 'cn0_range_dbhz' must be [low, high] with low < high.")

    gap = raw.get("session_gap_min")
    if isinstance(gap, bool) or not isinstance(gap, (int, float)) or gap <= 0:
        raise SummaryError(f"{path}: 'session_gap_min' must be a number of minutes, more than 0.")

    colors = raw.get("status_colors")
    if not isinstance(colors, dict) or set(colors) != set(STATUSES):
        raise SummaryError(f"{path}: 'status_colors' must give a colour for each of {', '.join(STATUSES)}.")

    rover = raw.get("rover")
    if not isinstance(rover, dict):
        raise SummaryError(f"{path}: 'rover' must be a mapping (max_residual_rms_m, speed_window_s, "
                           "reference_signal).")
    for key in ("max_residual_rms_m", "speed_window_s"):
        v = rover.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            raise SummaryError(f"{path}: 'rover.{key}' must be a number more than 0.")
    if rover.get("reference_signal") not in {s.id for s in specs}:
        raise SummaryError(f"{path}: 'rover.reference_signal' must be the id of one of the signals.")

    imagery = raw.get("imagery")
    if (not isinstance(imagery, dict) or not isinstance(imagery.get("enabled"), bool)
            or isinstance(imagery.get("target_pixels"), bool)
            or not isinstance(imagery.get("target_pixels"), int) or imagery["target_pixels"] < 100):
        raise SummaryError(f"{path}: 'imagery' must be a mapping with 'enabled' (true or false) and "
                           "'target_pixels' (a whole number, 100 or more).")

    return SummaryConfig(
        signals=tuple(specs),
        antennas=tuple(a.lower() for a in antennas),
        min_channel_s=float(min_channel_s),
        cn0_range_dbhz=(float(cn0[0]), float(cn0[1])),
        session_gap_min=float(gap),
        status_colors={k: str(v) for k, v in colors.items()},
        max_residual_rms_m=float(rover["max_residual_rms_m"]),
        speed_window_s=float(rover["speed_window_s"]),
        reference_signal=str(rover["reference_signal"]),
        imagery_enabled=imagery["enabled"],
        imagery_pixels=int(imagery["target_pixels"]),
    )


# ---------------------------------------------------------------------------
# Reading the outputs
# ---------------------------------------------------------------------------


@dataclass
class Channel:
    """One tracked satellite: C/N0 against seconds from the start of the collect."""

    sat_id: str
    time_s: np.ndarray
    cn0_dbhz: np.ndarray
    duration_s: float


@dataclass
class Entry:
    """The result of one signal on one collect."""

    experiment: str
    collect_id: str
    antenna: str
    signal: SignalSpec
    start: datetime
    duration_s: float
    status: str = "not_run"
    channels: list[Channel] = field(default_factory=list)
    epochs_solved: int | None = None
    epochs_total: int | None = None
    rms_m: float | None = None
    """Residual RMS that notebook 02 printed, with the position held at the mean fix.
    On a moving platform it includes the motion."""
    report_dir: Path | None = None
    tracking_path: Path | None = None
    solution: object | None = None
    """The per-epoch fixes (`solution_io.SolutionFile`, D-128), or None for a run
    of notebook 02 made before the fixes were saved."""
    rover_rms_m: float | None = None
    """Median over the epochs of the post-fit residual RMS of each epoch's own fix:
    the quality of a rover fix, with no position held."""

    @property
    def sat_ids(self) -> list[str]:
        return [c.sat_id for c in self.channels]

    @property
    def rms_text(self) -> str:
        """The RMS for a figure: the rover RMS, or the held RMS in brackets."""
        if self.rover_rms_m is not None:
            return f"{self.rover_rms_m:.1f} m"
        if self.rms_m is not None:
            return f"({self.rms_m:.0f} m)"
        return ""


def parse_collect_id(collect_id: str) -> tuple[datetime, str, str] | None:
    """Start time (UTC), band and antenna of a segment-join collect id, or None."""
    m = COLLECT_ID.match(collect_id)
    if not m:
        return None
    start = datetime.strptime(m["date"] + m["time"], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    return start, m["band"], m["antenna"]


def newest_reports(reports_dir: Path, experiments: Iterable[str]) -> dict[str, tuple[Path, dict]]:
    """
    The newest report folder of each collect id, with its run settings.

    A task that runs again (a retry) makes a new report folder; the old one stays.
    The newest one by its 'created' time is the result that counts.
    """
    found: dict[str, tuple[Path, dict]] = {}
    for exp in experiments:
        for settings_path in sorted((reports_dir / exp).glob("*/run_settings.json")):
            try:
                settings = json.loads(settings_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            cid = settings.get("collect_id")
            if not isinstance(cid, str):
                continue
            old = found.get(cid)
            if old is None or str(settings.get("created", "")) > str(old[1].get("created", "")):
                found[cid] = (settings_path.parent, settings)
    return found


def read_notebook(path: Path) -> tuple[int, str] | None:
    """(number of error outputs, all printed text) of an executed notebook, or None."""
    if not path.is_file():
        return None
    try:
        nb = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    errors, text = 0, []
    for cell in nb.get("cells", []):
        for out in cell.get("outputs", []) if cell.get("cell_type") == "code" else []:
            if out.get("output_type") == "error":
                errors += 1
            elif out.get("output_type") == "stream":
                t = out.get("text", "")
                text.append("".join(t) if isinstance(t, list) else str(t))
    return errors, "".join(text)


def parse_fix(text: str) -> tuple[int | None, int | None, float | None]:
    """(epochs solved, epochs in all, residual RMS [m]) from the text of notebook 02."""
    solved = total = rms = None
    m = re.search(r"epochs solved\s+([\d,]+)\s+of\s+([\d,]+)", text)
    if m:
        solved, total = int(m[1].replace(",", "")), int(m[2].replace(",", ""))
    m = re.search(r"residual RMS about the line\s+([\d.]+)\s*m", text)
    if m:
        rms = float(m[1])
    return solved, total, rms


def find_tracking_file(tracking_dir: Path, experiment: str, collect_id: str, signal_id: str,
                       navigation_dir: Path | None = None) -> Path | None:
    """
    The tracking file of one collect and signal, or None.

    Notebook 01 names it <collect id without date and time>_<signal>_<start>-<end>s.h5.
    The "_" after the signal id keeps GPS_L1C apart from GPS_L1CA.  A collect
    tracked over several spans has several files: the newest one with saved
    fixes (in `navigation_dir`) wins, else the newest one.
    """
    from .solution_io import SUFFIX

    short = collect_id[16:] if COLLECT_ID.match(collect_id) else collect_id
    files = [p for p in (tracking_dir / experiment).glob(f"{short}_{signal_id}_*.h5")
             if TRACK_FILE_SPAN.search(p.name)]
    if navigation_dir is not None:
        solved = [p for p in files if (navigation_dir / experiment / (p.stem + SUFFIX)).is_file()]
        files = solved or files
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def read_channels(path: Path) -> list[Channel]:
    """
    The C/N0 of each satellite in a tracking file, read with h5py alone.

    Only the small C/N0 data sets are read: a long block has GBs of correlator
    outputs that the report does not need.  The C/N0 of a channel is the sum of
    its components (data and pilot), as the total power of the signal.
    """
    import h5py

    channels = []
    with h5py.File(path, "r") as f:
        for sat_id in sorted(f.keys()):
            g = f[sat_id]
            if not isinstance(g, h5py.Group) or not all(
                    k in g for k in ("cn0_dbhz", "cn0_uptime_ms", "uptime_epoch_ms")):
                continue
            cn0 = np.asarray(g["cn0_dbhz"][()], dtype=float)
            if cn0.ndim == 1:
                cn0 = cn0[:, None]  # one component
            t_ms = np.asarray(g["cn0_uptime_ms"][()], dtype=float)
            epochs = g["uptime_epoch_ms"]
            duration_s = float(epochs[-1] - epochs[0]) / 1e3 if len(epochs) > 1 else 0.0
            with np.errstate(divide="ignore", invalid="ignore"):
                total = 10.0 * np.log10(np.nansum(10.0 ** (cn0 / 10.0), axis=1))
            total[~np.isfinite(total)] = np.nan
            channels.append(Channel(sat_id, t_ms / 1e3, total, duration_s))
    return channels


def classify(entry: Entry, nb01: tuple[int, str] | None, nb02: tuple[int, str] | None,
             min_channel_s: float) -> None:
    """
    Set the status of one entry from its notebooks and its tracked channels.

    - fix:       a channel is tracked, and notebook 02 ran clean and solved epochs.
    - tracked:   a channel is tracked, and notebook 02 failed or did not run.
    - no_signal: notebook 01 ran (or a tracking file exists), and no channel is
                 at least `min_channel_s` long.
    - not_run:   neither notebook 01 nor a tracking file.
    """
    entry.channels = [c for c in entry.channels if c.duration_s >= min_channel_s]
    if nb02 is not None:
        entry.epochs_solved, entry.epochs_total, entry.rms_m = parse_fix(nb02[1])
    if entry.channels:
        clean = nb02 is not None and nb02[0] == 0
        entry.status = "fix" if clean and (entry.epochs_solved or 0) > 0 else "tracked"
    elif nb01 is not None or entry.tracking_path is not None:
        entry.status = "no_signal"
    else:
        entry.status = "not_run"


def attach_solution(entry: Entry, navigation_dir: Path) -> None:
    """
    Read the per-epoch fixes of the entry's tracking run, when notebook 02 saved them.

    A saved file with fixes makes the status "fix", also when a later cell of
    notebook 02 (one after the position solution) failed: the track exists.
    """
    from . import solution_io

    assert entry.tracking_path is not None
    path = solution_io.solution_path(navigation_dir.parent, entry.experiment, entry.tracking_path)
    if not path.is_file():
        return
    try:
        sol = solution_io.load_solution(path)
    except (OSError, ValueError, KeyError) as exc:
        print(f"Warning: cannot read {path}: {exc}", file=sys.stderr)
        return
    entry.solution = sol
    # Only epochs with more satellites than unknowns (x, y, z, clock): with four
    # satellites the fix fits every range exactly, so its residual RMS is 0 m and
    # says nothing about the quality.  A run with only such epochs gets no rover RMS.
    good = sol.valid & np.isfinite(sol.residual_rms_m) & (sol.num_satellites > MIN_SATS_FOR_RMS - 1)
    if good.any():
        entry.rover_rms_m = float(np.median(sol.residual_rms_m[good]))
    if sol.valid.any() and entry.channels:
        entry.status = "fix"


def collect_entries(outputs: Path, experiment_glob: str, cfg: SummaryConfig) -> list[Entry]:
    """Every (collect, signal) of the matching experiments, with its result."""
    reports_dir, tracking_dir = outputs / "reports", outputs / "tracking"
    experiments = sorted({p.name for d in (reports_dir, tracking_dir) if d.is_dir()
                          for p in d.glob(experiment_glob) if p.is_dir()})
    if not experiments:
        raise SummaryError(f"no experiment folder matches {experiment_glob!r} in {reports_dir} or {tracking_dir}.")
    reports = newest_reports(reports_dir, experiments)

    # Collect ids from the reports and from the tracking file names.
    collects: dict[str, str] = {cid: s.get("experiment", "") for cid, (_, s) in reports.items()}
    for exp in experiments:
        for p in (tracking_dir / exp).glob("*.h5"):
            for spec in cfg.signals:
                tag = f"_{spec.id}_"
                if tag in p.name:
                    short = p.name.split(tag)[0]
                    cid = next((c for c in collects if c.endswith("_" + short) and collects[c] == exp), None)
                    if cid is None:
                        # No report: take the date and time from the experiment name.
                        m = re.search(r"(\d{8}_\d{6})$", exp)
                        if m:
                            collects.setdefault(f"{m[1]}_{short}", exp)
                    break

    entries = []
    for cid, exp in sorted(collects.items()):
        parsed = parse_collect_id(cid)
        if parsed is None or exp not in experiments:
            continue
        start, band, antenna = parsed
        if antenna not in cfg.antennas:
            continue
        report_dir, settings = reports.get(cid, (None, {}))
        duration_ms = (settings.get("request") or {}).get("track_duration_ms")
        for spec in cfg.signals:
            if spec.band != band:
                continue
            e = Entry(exp, cid, antenna, spec, start, float(duration_ms or 0) / 1e3, report_dir=report_dir)
            nb01 = nb02 = None
            if report_dir is not None:
                nb01 = read_notebook(report_dir / "notebooks" / f"01_{spec.notebook}.ipynb")
                nb02 = read_notebook(report_dir / "notebooks" / f"02_{spec.notebook}.ipynb")
            e.tracking_path = find_tracking_file(tracking_dir, exp, cid, spec.id, outputs / "navigation")
            if e.tracking_path is not None:
                e.channels = read_channels(e.tracking_path)
                if not e.duration_s:
                    m = TRACK_FILE_SPAN.search(e.tracking_path.name)
                    e.duration_s = float(int(m[2]) - int(m[1])) if m else 0.0
            classify(e, nb01, nb02, cfg.min_channel_s)
            if e.tracking_path is not None:
                attach_solution(e, outputs / "navigation")
            entries.append(e)
    if not entries:
        raise SummaryError(f"the experiments matching {experiment_glob!r} hold no collect of the configured "
                           "bands and antennas.")
    return entries


# ---------------------------------------------------------------------------
# Figures
# ---------------------------------------------------------------------------


def _time_axis(ax) -> None:
    """Time ticks that do not repeat: seconds appear when the span is short."""
    import matplotlib.dates as mdates

    locator = mdates.AutoDateLocator(minticks=4, maxticks=9)
    ax.xaxis.set_major_locator(locator)
    ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator, show_offset=False))


def _lanes(entries: list[Entry], cfg: SummaryConfig) -> list[tuple[str, SignalSpec]]:
    """(antenna, signal) pairs that have at least one entry, in config order."""
    present = {(e.antenna, e.signal.id) for e in entries}
    return [(a, s) for a in cfg.antennas for s in cfg.signals if (a, s.id) in present]


def _legend_handles(cfg: SummaryConfig):
    from matplotlib.patches import Patch

    return [Patch(color=cfg.status_colors[s], label=STATUS_TEXT[s]) for s in STATUSES]


def _bar_text(e: Entry) -> str:
    return str(len(e.channels)) if e.status in ("fix", "tracked") else ""


def sessions(entries: list[Entry], gap_min: float) -> list[list[Entry]]:
    """
    The entries in sessions: a new session starts after a gap of more than
    `gap_min` minutes with no collect.  One panel for each session keeps the
    timeline readable: two flights hours apart do not share one squeezed axis.
    """
    out: list[list[Entry]] = []
    end = None
    for e in sorted(entries, key=lambda x: x.start):
        if end is None or (e.start - end).total_seconds() > gap_min * 60:
            out.append([])
        out[-1].append(e)
        stop = e.start + timedelta(seconds=e.duration_s)
        end = stop if end is None or len(out[-1]) == 1 else max(end, stop)
    return out


def plot_timeline(entries: list[Entry], cfg: SummaryConfig):
    """
    The collects on a time axis, one lane for each antenna and signal.

    One panel for each session (see `sessions`).  The bar colour is the result;
    the number is the count of tracked satellites.
    """
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    lanes = _lanes(entries, cfg)
    groups = sessions(entries, cfg.session_gap_min)
    fig, axes = plt.subplots(len(groups), 1, figsize=(11.5, 1.3 + (0.32 * len(lanes) + 0.6) * len(groups)),
                             squeeze=False, dpi=130)
    for ax, group in zip(axes[:, 0], groups, strict=True):
        first = min(e.start for e in group)
        last = max(e.start + timedelta(seconds=e.duration_s) for e in group)
        for row, (ant, spec) in enumerate(lanes):
            for e in group:
                if e.antenna != ant or e.signal.id != spec.id:
                    continue
                x0 = mdates.date2num(e.start)
                width = max(e.duration_s, 1.0) / 86400.0
                ax.broken_barh([(x0, width)], (row - 0.4, 0.8), color=cfg.status_colors[e.status],
                               edgecolor="white", linewidth=0.6)
                if _bar_text(e):
                    ax.text(x0 + width / 2, row, _bar_text(e), ha="center", va="center", fontsize=7)
        ax.set_yticks(range(len(lanes)))
        ax.set_yticklabels([f"{a.upper()}  {s.label}" for a, s in lanes], fontsize=8)
        ax.invert_yaxis()
        _time_axis(ax)
        pad = (last - first) * 0.01
        ax.set_xlim(first - pad, last + pad)
        ax.set_title(f"{first:%Y-%m-%d %H:%M} to {last:%H:%M} UTC", fontsize=10, loc="left")
        ax.grid(axis="x", alpha=0.3)
        for k in range(1, len(cfg.antennas)):
            n = sum(1 for a, _ in lanes if cfg.antennas.index(a) < k)
            ax.axhline(n - 0.5, color="0.4", lw=0.8)
    axes[0, 0].legend(handles=_legend_handles(cfg), ncol=4, fontsize=8, loc="lower left",
                      bbox_to_anchor=(0.0, 1.08), frameon=False)
    fig.suptitle("Collects and the signals tracked on them (number = satellites tracked)", fontsize=11)
    fig.tight_layout()
    return fig


def _block_rows(entries: list[Entry]) -> list[str]:
    return sorted({e.experiment for e in entries})


def plot_matrix(entries: list[Entry], cfg: SummaryConfig):
    """The same results as a table: satellites tracked and the RMS of the fix."""
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    lanes = _lanes(entries, cfg)
    blocks = _block_rows(entries)
    by_key = {(e.experiment, e.antenna, e.signal.id): e for e in entries}
    fig, ax = plt.subplots(figsize=(1.6 + 0.95 * len(lanes), 1.6 + 0.42 * len(blocks)), dpi=130)
    for r, exp in enumerate(blocks):
        for c, (ant, spec) in enumerate(lanes):
            e = by_key.get((exp, ant, spec.id))
            status = e.status if e else "not_run"
            ax.add_patch(Rectangle((c, r), 1, 1, facecolor=cfg.status_colors[status], edgecolor="white", lw=1.5))
            if e and e.channels:
                text = f"{len(e.channels)}"
                if e.status == "fix" and e.rms_text:
                    text += f"\n{e.rms_text}"
                ax.text(c + 0.5, r + 0.5, text, ha="center", va="center", fontsize=7)
    ax.set_xlim(0, len(lanes))
    ax.set_ylim(len(blocks), 0)
    ax.set_xticks([c + 0.5 for c in range(len(lanes))])
    ax.set_xticklabels([f"{a.upper()}\n{s.label}" for a, s in lanes], fontsize=7)
    ax.xaxis.tick_top()
    durations = {}
    for e in entries:
        durations[e.experiment] = max(durations.get(e.experiment, 0.0), e.duration_s)
    ax.set_yticks([r + 0.5 for r in range(len(blocks))])
    ax.set_yticklabels([f"{b}  ({durations[b] / 60:.0f} min)" for b in blocks], fontsize=7)
    for k in range(1, len(cfg.antennas)):
        ax.axvline(sum(1 for a, _ in lanes if cfg.antennas.index(a) < k), color="0.2", lw=1.2)
    ax.tick_params(length=0)
    for side in ax.spines.values():
        side.set_visible(False)
    ax.legend(handles=_legend_handles(cfg), ncol=4, fontsize=7, loc="upper center",
              bbox_to_anchor=(0.5, -0.01), frameon=False)
    ax.set_title("Satellites tracked (at least the minimum time). Under it: median per-epoch residual RMS of the "
                 "rover fix.\nIn brackets: an older run with no saved fixes, RMS with the position held at the "
                 "mean fix (it includes the motion).", fontsize=9, pad=28)
    fig.tight_layout()
    return fig


def plot_block(experiment: str, entries: list[Entry], cfg: SummaryConfig):
    """
    The C/N0 of every tracked satellite over one whole block.

    One column for each antenna and one row for each signal, on one UTC axis, so
    the antennas and the constellations can be compared at the same time.
    """
    import matplotlib.pyplot as plt

    mine = [e for e in entries if e.experiment == experiment]
    specs = [s for s in cfg.signals if any(e.signal.id == s.id for e in mine)]
    fig, axes = plt.subplots(len(specs), len(cfg.antennas), figsize=(11.5, 1.2 + 1.75 * len(specs)),
                             sharex=True, sharey=True, squeeze=False, dpi=110)
    start = min(e.start for e in mine)
    end = max(e.start + timedelta(seconds=e.duration_s) for e in mine)
    for r, spec in enumerate(specs):
        for c, ant in enumerate(cfg.antennas):
            ax = axes[r, c]
            e = next((x for x in mine if x.signal.id == spec.id and x.antenna == ant), None)
            status = e.status if e else "not_run"
            ax.set_facecolor(cfg.status_colors[status] + "18")
            for ch in e.channels if e else []:
                t = [e.start + timedelta(seconds=float(s)) for s in ch.time_s]
                (line,) = ax.plot(t, ch.cn0_dbhz, lw=0.7, rasterized=True)
                good = np.flatnonzero(np.isfinite(ch.cn0_dbhz))
                if good.size:
                    k = good[-1]
                    ax.text(t[k], ch.cn0_dbhz[k], " " + ch.sat_id, fontsize=6, color=line.get_color(),
                            va="center", clip_on=True)
            title = f"{ant.upper()} {spec.label}: {STATUS_TEXT[status]}"
            if e and e.channels:
                title += f", {len(e.channels)} sat"
                if e.status == "fix" and e.rms_text:
                    title += f", RMS {e.rms_text}"
            ax.set_title(title, fontsize=8, loc="left")
            ax.grid(alpha=0.3)
            ax.set_ylim(*cfg.cn0_range_dbhz)
            ax.set_xlim(start, end + (end - start) * 0.06)
            if c == 0:
                ax.set_ylabel("C/N0 [dB-Hz]", fontsize=8)
            ax.tick_params(labelsize=7)
            _time_axis(ax)
    minutes = (end - start).total_seconds() / 60
    fig.suptitle(f"{experiment}: C/N0 of each tracked satellite over the whole block "
                 f"({start:%Y-%m-%d %H:%M:%S} UTC, {minutes:.0f} min)", fontsize=10)
    fig.tight_layout()
    return fig


def summary_rows(entries: list[Entry], cfg: SummaryConfig) -> list[list[str]]:
    """Counts of each result for each antenna and signal, for the first page."""
    rows = []
    for ant, spec in _lanes(entries, cfg):
        mine = [e for e in entries if e.antenna == ant and e.signal.id == spec.id]
        counts = [sum(e.status == s for e in mine) for s in STATUSES]
        sats = sorted({sid for e in mine for sid in e.sat_ids})
        rover = [e.rover_rms_m for e in mine if e.status == "fix" and e.rover_rms_m is not None]
        held = [e.rms_m for e in mine if e.status == "fix" and e.rms_m is not None]
        rms = f"{np.median(rover):.1f}" if rover else (f"({np.median(held):.0f})" if held else "-")
        tracks = sum(1 for e in mine if e.solution is not None and e.solution.valid.any())
        rows.append([f"{ant.upper()} {spec.label}", str(len(mine)), *map(str, counts),
                     str(len(sats)), str(tracks), rms])
    return rows


def plot_summary_page(entries: list[Entry], cfg: SummaryConfig, title: str, source: Path):
    """The first page: what was read, and the result counts as a table."""
    import matplotlib.pyplot as plt

    fig = plt.figure(figsize=(11.5, 8.0), dpi=110)
    blocks = _block_rows(entries)
    durations = {}
    for e in entries:
        durations[e.experiment] = max(durations.get(e.experiment, 0.0), e.duration_s)
    lines = [
        title,
        "",
        f"Source: {source}",
        f"Made: {datetime.now(UTC):%Y-%m-%d %H:%M} UTC",
        f"Blocks: {len(blocks)}, {sum(durations.values()) / 3600:.1f} h of samples in all "
        f"({min(e.start for e in entries):%Y-%m-%d} to {max(e.start for e in entries):%Y-%m-%d}).",
        f"A satellite counts as tracked at {cfg.min_channel_s:g} s or more. The result of a signal is "
        "taken from the newest report of its collect.",
        "The platform is a rover. Tracks: blocks with saved per-epoch fixes (notebook 02, D-128).",
        "RMS: median over the epochs of the post-fit residual RMS of each epoch's own fix.",
        "In brackets: blocks with no saved fixes, where only the residual RMS with the position held",
        "at the mean fix exists. It includes the motion, so it is not a quality figure for a rover.",
        f"Rover pages leave out epochs with a residual RMS above {cfg.max_residual_rms_m:g} m.",
    ]
    fig.text(0.04, 0.95, "\n".join(lines), va="top", fontsize=10, family="monospace")
    header = ["Antenna / signal", "Blocks", *[STATUS_TEXT[s] for s in STATUSES], "Sats seen",
              "Tracks", "Median RMS [m]"]
    ax = fig.add_axes((0.04, 0.05, 0.92, 0.55))
    ax.axis("off")
    table = ax.table(cellText=summary_rows(entries, cfg), colLabels=header, loc="upper center",
                     cellLoc="center")
    table.auto_set_font_size(False)
    table.set_fontsize(8)
    table.scale(1.0, 1.4)
    for (r, c), cell in table.get_celld().items():
        if r == 0:
            cell.set_text_props(weight="bold")
            if 2 <= c < 2 + len(STATUSES):
                cell.set_facecolor(cfg.status_colors[STATUSES[c - 2]] + "66")
    return fig


# ---------------------------------------------------------------------------
# Rover tracks (D-128)
# ---------------------------------------------------------------------------

GPS_EPOCH64 = np.datetime64("1980-01-06T00:00:00", "ms")


@dataclass
class Track:
    """The kept epochs of one solution: GPS time, local east/north/up, speed."""

    entry: Entry
    time: np.ndarray
    """datetime64[ms], GPS time."""
    enu_m: np.ndarray
    """(N, 3) about the reference of the page."""
    speed_mps: np.ndarray
    kept: int
    total: int


def enu_about(position_ecef_m: np.ndarray, reference_ecef_m: np.ndarray) -> np.ndarray:
    """East, north, up [m] of each ECEF row about one reference point."""
    from .solution_io import geodetic

    lat, lon, _ = geodetic(reference_ecef_m.reshape(1, 3))
    la, lo = np.radians(lat[0]), np.radians(lon[0])
    rot = np.array([
        [-np.sin(lo), np.cos(lo), 0.0],
        [-np.sin(la) * np.cos(lo), -np.sin(la) * np.sin(lo), np.cos(la)],
        [np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)],
    ])
    return (np.asarray(position_ecef_m, dtype=float) - reference_ecef_m) @ rot.T


def kept_epochs(entry: Entry, cfg: SummaryConfig) -> np.ndarray:
    """
    Epochs of a solution that go on the rover pages: a fix, a GPS time, and a
    post-fit residual RMS that is not above `max_residual_rms_m`.  An epoch with
    exactly four satellites has a residual of zero and is kept.
    """
    sol = entry.solution
    if sol is None:
        return np.zeros(0, dtype=bool)
    rms = sol.residual_rms_m
    return sol.valid & np.isfinite(sol.gps_time_s) & ~(rms > cfg.max_residual_rms_m)


def ground_speed(time_s: np.ndarray, east_m: np.ndarray, north_m: np.ndarray, window_s: float) -> np.ndarray:
    """
    Horizontal speed [m/s] at each epoch: the distance between the positions at
    t - window/2 and t + window/2 (interpolated), divided by the window.  A window
    of a few seconds averages the epoch noise, which at 10 epochs a second would
    otherwise give a speed of tens of m/s for a still antenna.
    """
    if len(time_s) < 2:
        return np.full(len(time_s), np.nan)
    half = window_s / 2.0
    lo, hi = time_s - half, time_s + half
    de = np.interp(hi, time_s, east_m) - np.interp(lo, time_s, east_m)
    dn = np.interp(hi, time_s, north_m) - np.interp(lo, time_s, north_m)
    speed = np.hypot(de, dn) / window_s
    edge = (lo < time_s[0]) | (hi > time_s[-1])
    speed[edge] = np.nan
    return speed


def make_track(entry: Entry, reference_ecef_m: np.ndarray, cfg: SummaryConfig) -> Track | None:
    """The `Track` of one entry, or None when it has no kept epoch."""
    keep = kept_epochs(entry, cfg)
    if not keep.any():
        return None
    sol = entry.solution
    t = sol.gps_time_s[keep]
    order = np.argsort(t)
    t = t[order]
    enu = enu_about(sol.position_ecef_m[keep][order], reference_ecef_m)
    return Track(
        entry=entry,
        time=GPS_EPOCH64 + np.round(t * 1e3).astype("timedelta64[ms]"),
        enu_m=enu,
        speed_mps=ground_speed(t, enu[:, 0], enu[:, 1], cfg.speed_window_s),
        kept=int(keep.sum()),
        total=len(keep),
    )


def block_reference(entries: list[Entry], cfg: SummaryConfig) -> np.ndarray | None:
    """
    The ECEF origin of a page: the median kept position of the reference signal
    on the first antenna, or of all solutions when that one has none.  A median
    keeps a few bad epochs from moving the origin.
    """
    def kept_positions(group: list[Entry]) -> np.ndarray:
        rows = [e.solution.position_ecef_m[kept_epochs(e, cfg)] for e in group if e.solution is not None]
        rows = [r for r in rows if len(r)]
        return np.vstack(rows) if rows else np.zeros((0, 3))

    preferred = [e for e in entries if e.signal.id == cfg.reference_signal and e.antenna == cfg.antennas[0]]
    for group in (preferred, entries):
        pos = kept_positions(group)
        if len(pos):
            return np.median(pos, axis=0)
    return None


def _robust_limits(values: list[np.ndarray], margin: float = 0.08, floor: float = 50.0) -> tuple[float, float]:
    """Axis limits from the 0.5 and 99.5 percentiles, so a few outliers do not set the scale."""
    v = np.concatenate([x[np.isfinite(x)] for x in values]) if values else np.zeros(0)
    if v.size == 0:
        return -floor, floor
    lo, hi = np.percentile(v, [0.5, 99.5])
    span = max(hi - lo, floor)
    mid = (hi + lo) / 2
    return mid - span * (0.5 + margin), mid + span * (0.5 + margin)


_IMAGERY_FAILED: list[str] = []
"""The reason when one imagery fetch failed in this run.  The other maps then skip
the fetch, so a server with no internet access waits for one time-out, not one
for each page."""

IMAGERY_CREDIT = "Imagery: Esri World Imagery"
MAX_ZOOM_STEPS = 4
"""Coarser zoom levels to try when a map needs more tiles than `basemap.MAX_TILES`."""


def add_imagery(ax, reference_ecef_m: np.ndarray, cfg: SummaryConfig) -> bool:
    """
    Draw satellite imagery under the map in `ax` (axes in km about the reference).
    Return True when it did.

    Why it can fail and the page still comes: the tiles come from the internet
    (`utils.basemap`, cached in RESOURCES_PATH/basemap_tiles).  A computer with no
    access, or no RESOURCES_PATH, gets one warning and maps with no imagery.
    The ENU frame of the tracks and the flat-Earth frame of the image agree to
    much less than a line width over a few km (see `utils/basemap.py`).
    """
    if not cfg.imagery_enabled or _IMAGERY_FAILED:
        return False
    from . import basemap
    from .solution_io import geodetic

    lat, lon, _ = geodetic(reference_ecef_m.reshape(1, 3))
    x0, x1 = ax.get_xlim()
    y0, y1 = ax.get_ylim()
    half_m = 1e3 * max(abs(x0), abs(x1), abs(y0), abs(y1))
    zoom = basemap.choose_zoom(half_m, float(lat[0]), target_pixels=cfg.imagery_pixels)
    bm = None
    try:
        for _ in range(MAX_ZOOM_STEPS):
            try:
                bm = basemap.fetch_satellite_basemap(float(lat[0]), float(lon[0]), half_m, zoom=zoom)
                break
            except ValueError:
                zoom -= 1  # too many tiles: a coarser image
    except Exception as exc:  # noqa: BLE001 - any network or file error: draw no imagery
        _IMAGERY_FAILED.append(f"{type(exc).__name__}: {exc}")
        print(f"Warning: no satellite imagery on the rover maps ({_IMAGERY_FAILED[0]}).", file=sys.stderr)
        return False
    if bm is None:
        return False
    e0, e1, n0, n1 = (v / 1e3 for v in bm.extent_m)
    ax.imshow(bm.image, extent=(e0, e1, n0, n1), zorder=0, interpolation="bilinear")
    ax.set_xlim(x0, x1)
    ax.set_ylim(y0, y1)
    # Bottom left: the legend often takes the bottom right.
    ax.text(0.01, 0.01, IMAGERY_CREDIT, transform=ax.transAxes, ha="left", va="bottom",
            fontsize=6, color="white")
    return True


def _halo(lw: float) -> list:
    """A white edge round a line, so it shows on dark imagery."""
    from matplotlib import patheffects

    return [patheffects.withStroke(linewidth=lw + 1.6, foreground="white", alpha=0.8)]


def plot_rover_block(experiment: str, entries: list[Entry], cfg: SummaryConfig):
    """
    The rover track of one block from every signal and antenna, or None when no
    solution of the block was saved.

    Left: the horizontal track, one colour for each signal, a solid line for the
    first antenna and a dashed line for the others.  Right: height, ground speed
    and the post-fit residual RMS of each epoch, on one GPS-time axis.  Two
    signals that agree show one track; a signal that does not agree is wrong.
    """
    import matplotlib.pyplot as plt

    mine = [e for e in entries if e.experiment == experiment and e.solution is not None]
    ref = block_reference(mine, cfg)
    if ref is None:
        return None
    tracks = [t for t in (make_track(e, ref, cfg) for e in mine) if t is not None]
    if not tracks:
        return None
    styles = {a: s for a, s in zip(cfg.antennas, ["-", "--", ":", "-."], strict=False)}

    fig = plt.figure(figsize=(11.5, 8.0), dpi=110)
    grid = fig.add_gridspec(3, 2, width_ratios=(1.05, 1.0), hspace=0.35, wspace=0.22)
    ax_map = fig.add_subplot(grid[:, 0])
    ax_h = fig.add_subplot(grid[0, 1])
    ax_v = fig.add_subplot(grid[1, 1], sharex=ax_h)
    ax_r = fig.add_subplot(grid[2, 1], sharex=ax_h)
    for tr in tracks:
        e = tr.entry
        label = f"{e.antenna.upper()} {e.signal.label} ({tr.kept:,}/{tr.total:,} ep)"
        kw = dict(color=e.signal.color, ls=styles.get(e.antenna, "-"), lw=0.9, rasterized=True)
        ax_map.plot(tr.enu_m[:, 0] / 1e3, tr.enu_m[:, 1] / 1e3, label=label, path_effects=_halo(0.9), **kw)
        ax_map.plot(tr.enu_m[0, 0] / 1e3, tr.enu_m[0, 1] / 1e3, "o", color=e.signal.color, ms=4,
                    mec="white")
        ax_h.plot(tr.time, tr.enu_m[:, 2], **kw)
        ax_v.plot(tr.time, tr.speed_mps, **kw)
        keep = kept_epochs(e, cfg)
        order = np.argsort(e.solution.gps_time_s[keep])
        ax_r.plot(tr.time, e.solution.residual_rms_m[keep][order], **kw)
    ax_map.set_xlim(*(v / 1e3 for v in _robust_limits([t.enu_m[:, 0] for t in tracks])))
    ax_map.set_ylim(*(v / 1e3 for v in _robust_limits([t.enu_m[:, 1] for t in tracks])))
    ax_map.set_aspect("equal", adjustable="box")
    imagery = add_imagery(ax_map, ref, cfg)
    ax_map.set_xlabel("East [km]")
    ax_map.set_ylabel("North [km]")
    ax_map.grid(alpha=0.3, color="white" if imagery else "#b0b0b0")
    ax_map.legend(fontsize=6.5, loc="best")
    ax_map.set_title("Horizontal track (dot = first epoch)", fontsize=9, loc="left")
    ax_h.set_ylim(*_robust_limits([t.enu_m[:, 2] for t in tracks], floor=20.0))
    ax_h.set_ylabel("Up [m]", fontsize=8)
    ax_v.set_ylim(0, max(5.0, float(np.nanpercentile(np.concatenate([t.speed_mps for t in tracks]), 99.5)) * 1.1)
                  if any(np.isfinite(t.speed_mps).any() for t in tracks) else 5.0)
    ax_v.set_ylabel(f"Ground speed [m/s]\n({cfg.speed_window_s:g} s window)", fontsize=8)
    ax_r.set_ylim(0, cfg.max_residual_rms_m)
    ax_r.set_ylabel("Residual RMS [m]", fontsize=8)
    ax_r.set_xlabel("GPS time", fontsize=8)
    for ax in (ax_h, ax_v, ax_r):
        ax.grid(alpha=0.3)
        ax.tick_params(labelsize=7)
        _time_axis(ax)
    from .solution_io import geodetic

    lat, lon, h = geodetic(ref.reshape(1, 3))
    fig.suptitle(f"{experiment}: rover track of every signal and antenna. Origin {lat[0]:.5f} N, "
                 f"{lon[0]:.5f} E, {h[0]:.0f} m (median of {cfg.reference_signal} {cfg.antennas[0].upper()})",
                 fontsize=10)
    return fig


def plot_rover_overview(entries: list[Entry], cfg: SummaryConfig):
    """
    All blocks on one map: the whole flight, or None when no block has a track.

    For each block it draws the reference signal on the first antenna, or the
    solution with the most kept epochs when that one is missing.  One colour for
    each block, with its start time in the legend.
    """
    import matplotlib.pyplot as plt

    chosen = []
    for exp in _block_rows(entries):
        cands = [e for e in entries if e.experiment == exp and e.solution is not None and kept_epochs(e, cfg).any()]
        if not cands:
            continue
        pref = [e for e in cands if e.signal.id == cfg.reference_signal and e.antenna == cfg.antennas[0]]
        chosen.append(pref[0] if pref else max(cands, key=lambda e: int(kept_epochs(e, cfg).sum())))
    if not chosen:
        return None
    ref = np.median(np.vstack([e.solution.position_ecef_m[kept_epochs(e, cfg)] for e in chosen]), axis=0)
    fig, ax = plt.subplots(figsize=(11.5, 8.0), dpi=110)
    cmap = plt.get_cmap("tab20")
    tracks = []
    for i, e in enumerate(chosen):
        tr = make_track(e, ref, cfg)
        if tr is None:
            continue
        tracks.append(tr)
        color = cmap(i % 20)
        ax.plot(tr.enu_m[:, 0] / 1e3, tr.enu_m[:, 1] / 1e3, color=color, lw=1.0, rasterized=True,
                path_effects=_halo(1.0),
                label=f"{str(tr.time[0])[:16].replace('T', ' ')}  {e.experiment}  "
                      f"({e.antenna.upper()} {e.signal.label})")
        ax.plot(tr.enu_m[0, 0] / 1e3, tr.enu_m[0, 1] / 1e3, "o", color=color, ms=4, mec="white")
    ax.set_xlim(*(v / 1e3 for v in _robust_limits([t.enu_m[:, 0] for t in tracks])))
    ax.set_ylim(*(v / 1e3 for v in _robust_limits([t.enu_m[:, 1] for t in tracks])))
    ax.set_aspect("equal", adjustable="box")
    imagery = add_imagery(ax, ref, cfg)
    ax.set_xlabel("East [km]")
    ax.set_ylabel("North [km]")
    ax.grid(alpha=0.3, color="white" if imagery else "#b0b0b0")
    ax.legend(fontsize=7, loc="best", title="Block start (GPS time)", title_fontsize=7)
    from .solution_io import geodetic

    lat, lon, h = geodetic(ref.reshape(1, 3))
    ax.set_title(f"Rover track of all blocks (dot = start). Origin {lat[0]:.5f} N, {lon[0]:.5f} E, "
                 f"{h[0]:.0f} m", fontsize=10)
    fig.tight_layout()
    return fig


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def write_csv(entries: list[Entry], path: Path) -> None:
    """One row for each collect and signal, for a spreadsheet."""
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["experiment", "collect_id", "antenna", "signal", "start_utc", "duration_s", "status",
                    "satellites", "sat_ids", "epochs_solved", "epochs_total", "rms_held_m",
                    "rover_rms_median_m", "report_dir", "tracking_file", "solution_file"])
        for e in entries:
            w.writerow([e.experiment, e.collect_id, e.antenna, e.signal.id, e.start.isoformat(),
                        f"{e.duration_s:.0f}", e.status, len(e.channels), " ".join(e.sat_ids),
                        e.epochs_solved if e.epochs_solved is not None else "",
                        e.epochs_total if e.epochs_total is not None else "",
                        f"{e.rms_m:.2f}" if e.rms_m is not None else "",
                        f"{e.rover_rms_m:.2f}" if e.rover_rms_m is not None else "",
                        e.report_dir or "", e.tracking_path or "",
                        e.solution.path if e.solution is not None else ""])


def make_report(outputs: Path, experiment_glob: str, name: str, cfg: SummaryConfig,
                out_dir: Path | None = None) -> Path:
    """
    Write summary.pdf, summary.csv and the PNG of each page; return the folder.

    The default folder is <outputs>/reports/batch_summary/<name>_<UTC time>/, so
    the PC copy of utils.server_sync also gets a report made on the server.
    """
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.backends.backend_pdf import PdfPages

    entries = collect_entries(outputs, experiment_glob, cfg)
    if out_dir is None:
        out_dir = outputs / "reports" / "batch_summary" / f"{name}_{datetime.now(UTC):%Y%m%d_%H%M%S}"
    out_dir.mkdir(parents=True, exist_ok=True)
    write_csv(entries, out_dir / "summary.csv")
    pages = [
        ("00_summary", plot_summary_page(entries, cfg, f"Batch summary: {name}", outputs)),
        ("01_timeline", plot_timeline(entries, cfg)),
        ("02_matrix", plot_matrix(entries, cfg)),
    ]
    overview = plot_rover_overview(entries, cfg)
    if overview is not None:
        pages.append(("03_rover_overview", overview))
    for exp in _block_rows(entries):
        pages.append((f"block_{exp}", plot_block(exp, entries, cfg)))
        rover = plot_rover_block(exp, entries, cfg)
        if rover is not None:
            pages.append((f"rover_{exp}", rover))
    with PdfPages(out_dir / "summary.pdf") as pdf:
        for stem, fig in pages:
            pdf.savefig(fig)
            fig.savefig(out_dir / f"{stem}.png")
            plt.close(fig)
    return out_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m utils.batch_summary", description=__doc__.split("\n\n")[0])
    parser.add_argument("--outputs", type=Path, help="Outputs folder with reports/ and tracking/ "
                        "(default: OUTPUTS_PATH of .env)")
    parser.add_argument("--experiments", required=True, help='Glob of experiment folders, for example "rrf2_*"')
    parser.add_argument("--name", help="Name of the report (default: the glob without *)")
    parser.add_argument("--out", type=Path, help="Folder for the report (default: under <outputs>/reports/batch_summary)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
        outputs = args.outputs
        if outputs is None:
            from utils import environment_variables

            outputs = Path(environment_variables.get_outputs_path())
        name = args.name or (args.experiments.replace("*", "").strip("_") or "batch")
        out = make_report(outputs.expanduser(), args.experiments, name, cfg, args.out)
    except SummaryError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"Report: {out / 'summary.pdf'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
