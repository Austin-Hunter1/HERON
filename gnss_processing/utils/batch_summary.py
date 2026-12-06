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
4. one page for each collect block: the C/N0 of each satellite over the whole
   block, one column for each antenna and one row for each signal.

It reads only `reports/` and `tracking/` of an outputs folder, so it runs the
same on the server and on the PC copy that `utils.server_sync` makes.  It does
not read the batch logs: those stay on the server.

Where each fact comes from:
- the result of a notebook: the executed notebook in the newest report folder of
  the collect (`reports/<experiment>/<run>/notebooks/01_GalE1.ipynb`).  A cell
  with an error output is a failed notebook.
- the fix: the text that notebook 02 prints ("epochs solved", "residual RMS").
- the tracked satellites and their C/N0: the tracking file of notebook 01.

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
COLLECT_ID = re.compile(r"^(?P<date>\d{8})_(?P<time>\d{6})_(?P<band>[a-z0-9]+)_(?P<antenna>[a-z0-9]+)$")
"""Collect ids of segment joins (D-119): <UTC date>_<UTC time>_<band>_<antenna>."""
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


@dataclass(frozen=True)
class SummaryConfig:
    """`configs/batch_summary.yml`, checked."""

    signals: tuple[SignalSpec, ...]
    antennas: tuple[str, ...]
    min_channel_s: float
    cn0_range_dbhz: tuple[float, float]
    session_gap_min: float
    status_colors: dict[str, str]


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
                                              for k in ("id", "notebook", "label", "band")):
            raise SummaryError(f"{path}: signals[{i}] needs the text keys id, notebook, label, band.")
        specs.append(SignalSpec(s["id"], s["notebook"], s["label"], s["band"].lower()))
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

    return SummaryConfig(
        signals=tuple(specs),
        antennas=tuple(a.lower() for a in antennas),
        min_channel_s=float(min_channel_s),
        cn0_range_dbhz=(float(cn0[0]), float(cn0[1])),
        session_gap_min=float(gap),
        status_colors={k: str(v) for k, v in colors.items()},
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
    report_dir: Path | None = None
    tracking_path: Path | None = None

    @property
    def sat_ids(self) -> list[str]:
        return [c.sat_id for c in self.channels]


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


def find_tracking_file(tracking_dir: Path, experiment: str, collect_id: str, signal_id: str) -> Path | None:
    """
    The newest tracking file of one collect and signal, or None.

    Notebook 01 names it <collect id without date and time>_<signal>_<start>-<end>s.h5.
    The "_" after the signal id keeps GPS_L1C apart from GPS_L1CA.
    """
    short = collect_id[16:] if COLLECT_ID.match(collect_id) else collect_id
    files = [p for p in (tracking_dir / experiment).glob(f"{short}_{signal_id}_*.h5")
             if TRACK_FILE_SPAN.search(p.name)]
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
            e.tracking_path = find_tracking_file(tracking_dir, exp, cid, spec.id)
            if e.tracking_path is not None:
                e.channels = read_channels(e.tracking_path)
                if not e.duration_s:
                    m = TRACK_FILE_SPAN.search(e.tracking_path.name)
                    e.duration_s = float(int(m[2]) - int(m[1])) if m else 0.0
            classify(e, nb01, nb02, cfg.min_channel_s)
            entries.append(e)
    if not entries:
        raise SummaryError(f"the experiments matching {experiment_glob!r} hold no collect of the configured "
                           "bands and antennas.")
    return entries


# ---------------------------------------------------------------------------
# Figures
# ---------------------------------------------------------------------------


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
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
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
                if e.status == "fix" and e.rms_m is not None:
                    text += f"\n{e.rms_m:.0f} m"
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
    ax.set_title("Satellites tracked (at least the minimum time). Under it: residual RMS with the position "
                 "held at the mean fix (it includes the motion of the platform)", fontsize=9, pad=28)
    fig.tight_layout()
    return fig


def plot_block(experiment: str, entries: list[Entry], cfg: SummaryConfig):
    """
    The C/N0 of every tracked satellite over one whole block.

    One column for each antenna and one row for each signal, on one UTC axis, so
    the antennas and the constellations can be compared at the same time.
    """
    import matplotlib.dates as mdates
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
                if e.status == "fix" and e.rms_m is not None:
                    title += f", RMS at mean fix {e.rms_m:.0f} m"
            ax.set_title(title, fontsize=8, loc="left")
            ax.grid(alpha=0.3)
            ax.set_ylim(*cfg.cn0_range_dbhz)
            ax.set_xlim(start, end + (end - start) * 0.06)
            if c == 0:
                ax.set_ylabel("C/N0 [dB-Hz]", fontsize=8)
            ax.tick_params(labelsize=7)
            ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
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
        rms = [e.rms_m for e in mine if e.status == "fix" and e.rms_m is not None]
        rows.append([f"{ant.upper()} {spec.label}", str(len(mine)), *map(str, counts),
                     str(len(sats)), f"{np.median(rms):.0f}" if rms else "-"])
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
        "RMS: residual RMS of notebook 02 with the position held at the mean fix of the block.",
        "The platform moves, so this RMS includes the motion. It is not the accuracy of the fix.",
    ]
    fig.text(0.04, 0.95, "\n".join(lines), va="top", fontsize=10, family="monospace")
    header = ["Antenna / signal", "Blocks", *[STATUS_TEXT[s] for s in STATUSES], "Sats seen",
              "Median RMS [m]"]
    ax = fig.add_axes((0.04, 0.08, 0.92, 0.6))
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
# Report
# ---------------------------------------------------------------------------


def write_csv(entries: list[Entry], path: Path) -> None:
    """One row for each collect and signal, for a spreadsheet."""
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["experiment", "collect_id", "antenna", "signal", "start_utc", "duration_s", "status",
                    "satellites", "sat_ids", "epochs_solved", "epochs_total", "rms_m", "report_dir",
                    "tracking_file"])
        for e in entries:
            w.writerow([e.experiment, e.collect_id, e.antenna, e.signal.id, e.start.isoformat(),
                        f"{e.duration_s:.0f}", e.status, len(e.channels), " ".join(e.sat_ids),
                        e.epochs_solved if e.epochs_solved is not None else "",
                        e.epochs_total if e.epochs_total is not None else "",
                        f"{e.rms_m:.2f}" if e.rms_m is not None else "",
                        e.report_dir or "", e.tracking_path or ""])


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
    for exp in _block_rows(entries):
        pages.append((f"block_{exp}", plot_block(exp, entries, cfg)))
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
