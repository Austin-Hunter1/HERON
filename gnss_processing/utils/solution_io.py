"""
Save and load the per-epoch position solutions of notebook 02 (D-128).

Why: notebook 02 solves one fix for each measurement epoch, but it kept them
only in memory and printed the mean.  RRF2 is a rover (the platform moves), so
the mean says little; the track is the result.  Notebook 02 now writes every
epoch to an HDF5 file, and `utils.batch_summary` reads those files to draw the
track of each signal and antenna.

Where: <OUTPUTS_PATH>/navigation/<experiment>/<tracking file stem>_solution.h5,
next to the tracking file of the same run (<OUTPUTS_PATH>/tracking/<experiment>/
<tracking file stem>.h5).  `utils.server_sync` copies the folder to the PC.

What one file holds (one row for each epoch, NaN where no fix was possible):
    epoch_uptime_ms     receiver uptime of the epoch
    gps_time_s          seconds since the GPS epoch (1980-01-06), in GPS time,
                        also for BeiDou (BDT is converted).  NaN without a week.
                        `load_solution` computes it again from receive_tow_s,
                        week and time_system, and does not read it.
    receive_tow_s       the time of week of the solve, in its own time system
    position_ecef_m     (N, 3)
    latitude_deg, longitude_deg, height_m
    clock_bias_m        receiver clock bias
    num_satellites      satellites used
    residual_rms_m      RMS of the post-fit residuals of the epoch.  This is the
                        quality figure for a rover: it does not hold the position.
    pdop, hdop, vdop    when the solver gave them
Attributes: format_version, collect_id, experiment_name, signal_type_id,
time_system, week, sat_ids (JSON), tracking_file, git_commit.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .time_systems import GPST_MINUS_BDT_S, SECONDS_PER_WEEK

FORMAT_VERSION = 1
SUFFIX = "_solution.h5"
DOP_NAMES = ("pdop", "hdop", "vdop")


@dataclass
class SolutionFile:
    """One solution file, read back."""

    path: Path
    collect_id: str
    experiment_name: str
    signal_type_id: str
    time_system: str
    sat_ids: list[str]
    epoch_uptime_ms: np.ndarray
    gps_time_s: np.ndarray
    position_ecef_m: np.ndarray
    latitude_deg: np.ndarray
    longitude_deg: np.ndarray
    height_m: np.ndarray
    clock_bias_m: np.ndarray
    num_satellites: np.ndarray
    residual_rms_m: np.ndarray
    dop: dict[str, np.ndarray]

    @property
    def valid(self) -> np.ndarray:
        """Epochs with a fix."""
        return np.isfinite(self.position_ecef_m[:, 0])


def solution_path(outputs_path: Path, experiment_name: str, tracking_path: Path) -> Path:
    """The solution file that belongs to one tracking file."""
    return Path(outputs_path) / "navigation" / experiment_name / (Path(tracking_path).stem + SUFFIX)


def gps_seconds(receive_tow_s: np.ndarray, week: int | None, time_system: str) -> np.ndarray:
    """
    Seconds since the GPS epoch for each epoch, in GPS time.

    `week` is a GPS week for every signal: notebook 02 gives `obs.week` from
    `utils.decoded_week`, which turns a BeiDou week into a GPS week.  Only the
    time of week is in `time_system`.  So a BeiDou (BDT) time of week only moves
    by the 14 s that BDT is behind GPS time; the week does not change.  (Before
    this was found, the BDT week was converted again, which put the BeiDou
    epochs 1356 weeks late; `load_solution` computes the time again, so old
    files read correctly.)

    The time of week can wrap at the end of a week inside one run, so a time of
    week far below the first one belongs to the next week.  Known limit: in the
    14 s at the start of a GPS week, a BDT time of week still counts the old
    week; the result is then one week early.
    """
    tow = np.asarray(receive_tow_s, dtype=float)
    if time_system not in ("GPST", "BDT"):
        raise ValueError(f"unknown time system {time_system!r}; expected 'GPST' or 'BDT'.")
    if week is None or tow.size == 0:
        return np.full(tow.shape, np.nan)
    first = tow[np.isfinite(tow)][0] if np.isfinite(tow).any() else 0.0
    weeks = np.where(tow < first - SECONDS_PER_WEEK / 2, week + 1, week)
    shift = GPST_MINUS_BDT_S if time_system == "BDT" else 0.0
    return weeks * float(SECONDS_PER_WEEK) + tow + shift


def geodetic(position_ecef_m: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Latitude [deg], longitude [deg] and height [m] of each row (NaN stays NaN)."""
    from gnss_tools.coords.utils import ecf2geo

    pos = np.asarray(position_ecef_m, dtype=float).reshape(-1, 3)
    lat = np.full(len(pos), np.nan)
    lon = np.full(len(pos), np.nan)
    h = np.full(len(pos), np.nan)
    good = np.isfinite(pos).all(axis=1)
    if good.any():
        # gnss_tools gives (longitude, latitude, height): see utils.navigation.
        geo = np.atleast_2d(ecf2geo(pos[good]))
        lon[good], lat[good], h[good] = geo[:, 0], geo[:, 1], geo[:, 2]
    return lat, lon, h


def residual_rms(residuals_m: np.ndarray) -> np.ndarray:
    """RMS over the satellites of each epoch, ignoring unused (NaN) entries."""
    r = np.asarray(residuals_m, dtype=float)
    if r.ndim != 2 or r.shape[1] == 0:
        return np.full(len(r), np.nan)
    used = np.isfinite(r)
    count = used.sum(axis=1)
    total = np.where(used, r * r, 0.0).sum(axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(count > 0, np.sqrt(total / np.maximum(count, 1)), np.nan)


def save_solution(path: Path, solution, *, week: int | None, time_system: str, collect_id: str,
                  experiment_name: str, signal_type_id: str, tracking_path: Path | None = None) -> Path:
    """
    Write a `navigation.SolutionSeries` to `path`; return the path.

    `week` and `time_system` come from the observables the solve used
    (`obs.week`, `obs.time_system`).
    """
    import h5py

    from .tracking_io import _git_commit

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pos = np.asarray(solution.position_ecef_m, dtype=float)
    lat, lon, h = geodetic(pos)
    with h5py.File(path, "w") as f:
        f.attrs["format_version"] = FORMAT_VERSION
        f.attrs["collect_id"] = collect_id
        f.attrs["experiment_name"] = experiment_name
        f.attrs["signal_type_id"] = signal_type_id
        f.attrs["time_system"] = time_system
        f.attrs["week"] = -1 if week is None else int(week)
        f.attrs["sat_ids"] = json.dumps(list(solution.sat_ids))
        f.attrs["tracking_file"] = "" if tracking_path is None else Path(tracking_path).name
        f.attrs["git_commit"] = _git_commit()
        f["epoch_uptime_ms"] = np.asarray(solution.epoch_uptime_ms, dtype=float)
        f["receive_tow_s"] = np.asarray(solution.receive_time_s, dtype=float)
        f["gps_time_s"] = gps_seconds(solution.receive_time_s, week, time_system)
        f["position_ecef_m"] = pos
        f["latitude_deg"], f["longitude_deg"], f["height_m"] = lat, lon, h
        f["clock_bias_m"] = np.asarray(solution.clock_bias_m, dtype=float)
        f["num_satellites"] = np.asarray(solution.num_satellites, dtype=np.int16)
        f["residual_rms_m"] = residual_rms(solution.residuals_m)
        for name in DOP_NAMES:
            values = (solution.dop or {}).get(name)
            if values is not None:
                f[name] = np.asarray(values, dtype=float)
    return path


def load_solution(path: Path) -> SolutionFile:
    """Read a solution file.  A newer format version is refused."""
    import h5py

    path = Path(path)
    with h5py.File(path, "r") as f:
        version = int(f.attrs.get("format_version", 0))
        if version > FORMAT_VERSION:
            raise ValueError(f"{path} has format version {version}; this code reads up to {FORMAT_VERSION}. "
                             "Pull the newer code.")
        # The GPS time is computed again from the stored week and time of week,
        # not read: files written before the BeiDou week fix have a wrong
        # gps_time_s for BDT (see gps_seconds).
        week = int(f.attrs.get("week", -1))
        time_system = str(f.attrs["time_system"])
        gps_time_s = gps_seconds(f["receive_tow_s"][()], None if week < 0 else week, time_system)
        return SolutionFile(
            path=path,
            collect_id=str(f.attrs["collect_id"]),
            experiment_name=str(f.attrs["experiment_name"]),
            signal_type_id=str(f.attrs["signal_type_id"]),
            time_system=str(f.attrs["time_system"]),
            sat_ids=list(json.loads(str(f.attrs["sat_ids"]))),
            epoch_uptime_ms=f["epoch_uptime_ms"][()],
            gps_time_s=gps_time_s,
            position_ecef_m=f["position_ecef_m"][()],
            latitude_deg=f["latitude_deg"][()],
            longitude_deg=f["longitude_deg"][()],
            height_m=f["height_m"][()],
            clock_bias_m=f["clock_bias_m"][()],
            num_satellites=f["num_satellites"][()],
            residual_rms_m=f["residual_rms_m"][()],
            dop={n: f[n][()] for n in DOP_NAMES if n in f},
        )
