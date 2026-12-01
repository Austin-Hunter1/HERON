"""
Sample time ("uptime", ms from the start of the sample stream) to GPS time.

Plan section 3.3 and D-100: the time comes from the notebook 02 decoded time
anchor and the receiver clock series; the PPS is a cross-check.

    t_GPST(u) = t_anchor + (u - u_anchor) / 1000 - (dt_rx(u) - dt_rx(u_anchor))

In the direct-referenced model the clock cancels, and the geometry only needs
the time to about 1 ms (a drone at 10 m/s moves 1 cm). So a linear map is
enough; the clock drift term is kept for the absolute model (Mode B).

`TimeBase` is read from a small YAML file with the keys `uptime_anchor_ms`,
`gpst_anchor_s` and `clock_drift_s_per_s` (`load_timebase`).  Notebook 02 writes that
file (D-111, closes concern C-2): `from_navigation_solution` fits the line from its
clock solution, and `save_timebase` writes it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import yaml

C = 299_792_458.0
WEEK_S = 604_800.0
# BDT = GPST - 14 s: a BDT receive time is moved to GPST by adding this.
GPST_MINUS_BDT_S = 14.0


@dataclass(frozen=True)
class TimeBase:
    """A linear map from uptime (ms) to continuous GPS seconds."""

    uptime_anchor_ms: float
    gpst_anchor_s: float
    clock_drift_s_per_s: float = 0.0
    clock_offset_at_anchor_s: float = 0.0
    source: str = ""

    def gpst(self, uptime_ms) -> np.ndarray:
        """
        GPS (system) time t (s) of the samples at `uptime_ms`.

        The receiver clock is already removed here: t = T - dt_rx (D-105). Code that
        uses this time must not add dt_rx again. `gpst_anchor_s` is taken as the TRUE
        GPS time at `uptime_anchor_ms` (notebook 02's decoded anchor), so
        `clock_offset_at_anchor_s` does not enter this map.
        """
        du = (np.asarray(uptime_ms, dtype=float) - self.uptime_anchor_ms) * 1e-3
        return self.gpst_anchor_s + du * (1.0 - self.clock_drift_s_per_s)

    def receiver_clock_s(self, uptime_ms) -> np.ndarray:
        """
        Receiver clock offset dt_rx = T - t (s) at `uptime_ms` (D-105 sign: positive
        when the receiver clock runs ahead of GPS time).

        For reports and checks only. `gpst()` already contains this term, so the
        models (Mode A and Mode B) do not use it.
        """
        du = (np.asarray(uptime_ms, dtype=float) - self.uptime_anchor_ms) * 1e-3
        return self.clock_offset_at_anchor_s + self.clock_drift_s_per_s * du

    def uptime(self, gpst_s) -> np.ndarray:
        """The inverse map."""
        dt = (np.asarray(gpst_s, dtype=float) - self.gpst_anchor_s) / (
            1.0 - self.clock_drift_s_per_s)
        return self.uptime_anchor_ms + 1e3 * dt


def load_timebase(path: str | Path) -> TimeBase:
    """Read a TimeBase from YAML (see the module docstring for the keys)."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    for key in ("uptime_anchor_ms", "gpst_anchor_s"):
        if key not in data:
            raise ValueError(f"{path}: missing '{key}'")
    return TimeBase(float(data["uptime_anchor_ms"]), float(data["gpst_anchor_s"]),
                    float(data.get("clock_drift_s_per_s", 0.0)),
                    float(data.get("clock_offset_at_anchor_s", 0.0)), f"file:{Path(path).name}")


def from_navigation_solution(epoch_uptime_ms, receive_time_s, clock_bias_m, valid, *, week: int,
                             time_system: str = "GPST", source: str = "") -> TimeBase:
    """
    The time base from a notebook 02 position (or clock) solution (D-111).

    Notebook 02 builds each receive time as a nominal value that advances exactly with
    uptime, and its pseudorange is c (receive - transmit) = range + b.  So the true GPS
    time of an epoch is t = receive - b / c, and a straight line of t against uptime is
    the map this class holds:

        t(u) = gpst_anchor + (u - u_anchor) / 1000 * (1 - drift)

    with `drift` the receiver clock rate (s/s, positive when the receiver clock runs
    fast).  The anchor is the epoch nearest the middle of the valid span.  `week` is the
    GPS week of the receive times; a BDT solution (`time_system` "BDT") is moved to GPST.
    `clock_offset_at_anchor_s` keeps b / c at the anchor, which is relative to notebook
    02's nominal receive time and is for reports only.
    """
    u = np.asarray(epoch_uptime_ms, dtype=float)
    rx = np.asarray(receive_time_s, dtype=float)
    b = np.asarray(clock_bias_m, dtype=float)
    good = np.asarray(valid, dtype=bool) & np.isfinite(u) & np.isfinite(rx) & np.isfinite(b)
    if good.sum() < 2:
        raise ValueError("the solution has fewer than two valid epochs; no time base can be fitted")
    if time_system not in ("GPST", "BDT"):
        raise ValueError(f"time_system {time_system!r}; allowed: GPST, BDT")
    t_true = rx[good] - b[good] / C + (GPST_MINUS_BDT_S if time_system == "BDT" else 0.0)
    du_s = (u[good] - u[good][0]) * 1e-3
    slope, intercept = np.polyfit(du_s, t_true - t_true[0], 1)
    k = int(np.argmin(np.abs(u[good] - np.median(u[good]))))
    u_anchor = float(u[good][k])
    t_anchor = float(t_true[0] + intercept + slope * du_s[k])
    return TimeBase(u_anchor, week * WEEK_S + t_anchor, float(1.0 - slope),
                    float(b[good][k] / C), source)


def save_timebase(path: str | Path, tb: TimeBase, *, notes: dict | None = None) -> Path:
    """Write `tb` as the YAML that `load_timebase` reads, with optional notes (provenance)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "uptime_anchor_ms": float(tb.uptime_anchor_ms),
        "gpst_anchor_s": float(tb.gpst_anchor_s),
        "clock_drift_s_per_s": float(tb.clock_drift_s_per_s),
        "clock_offset_at_anchor_s": float(tb.clock_offset_at_anchor_s),
        "source": tb.source,
    }
    if notes:
        data["notes"] = notes
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path
