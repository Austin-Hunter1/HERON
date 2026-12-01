"""
Save and load notebook 03 results: `<OUTPUTS_PATH>/openloop/<experiment>/*.h5`
(plan 11.2; the name is built by `openloop_path`).

One file per (collect, band, nadir channel). One group per satellite. Every raw
complex waveform is kept, because notebook 04 (CWF, D-101) needs them. The
provenance attributes say which models made the file, so a file made with other
models is never mistaken for this one.
"""

from __future__ import annotations

import json
from pathlib import Path

import h5py
import numpy as np

FORMAT_VERSION = 1

_ARRAYS = ("periods", "uptime_ms", "duration_ms", "lags_chips", "doppler_offsets_hz",
           "waveforms", "model_code_phase_ms", "model_carrier_cycles", "model_doppler_hz",
           "model_excess_m")
# Written since D-105. A file without it was made when the excess ionosphere was
# zero, so the phase excess equals the group excess and `load` fills it from that.
_OPTIONAL = ("model_excess_phase_m",)


def openloop_path(outputs_path: str | Path, *, experiment_name: str, collect_label: str,
                  signal_type_ids, sat_id: str, polarization: str) -> Path:
    """
    Where notebook 03 writes one result file:

        <outputs>/openloop/<experiment>/<collect label>_<signals>_<sat>_<pol>.h5

    `<signals>` joins the signal type ids of the bands in the file with "+", for
    example `GPS_L1CA+GPS_L5`. Why all four parts: the old name
    (`nb03_<mode>_<sat>_<pol>.h5` in one flat folder) had no experiment, collect
    or signal, so two flights overwrote each other, and so did two signals of one
    satellite (GPS L1 C/A and L1C are both `G01`). The satellite id carries the
    constellation letter (G, C, E), so the constellations stay apart as well.
    """
    signals = "+".join(signal_type_ids)
    if not signals:
        raise ValueError("openloop_path needs at least one signal type id")
    name = f"{collect_label}_{signals}_{sat_id}_{polarization}.h5"
    return Path(outputs_path) / "openloop" / experiment_name / name


def save(path: str | Path, runs: dict, *, provenance: dict, products: dict | None = None) -> Path:
    """
    Write `runs` (sat_id -> OpenLoopOutput) and optional `products`
    (sat_id -> dict of arrays: phase, C/N0, filter output, leakage, geometry).
    """
    from utils.tracking_io import _git_commit

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with h5py.File(path, "w") as f:
        f.attrs["format_version"] = FORMAT_VERSION
        f.attrs["git_commit"] = _git_commit()
        f.attrs["provenance"] = json.dumps(provenance, default=str)
        for sat_id, ol in runs.items():
            g = f.create_group(sat_id)
            for name in _ARRAYS:
                g.create_dataset(name, data=np.asarray(getattr(ol, name)),
                                 compression="gzip" if name == "waveforms" else None)
            for name in _OPTIONAL:
                value = getattr(ol, name, None)
                if value is not None:
                    g.create_dataset(name, data=np.asarray(value))
            g.attrs["component_names"] = json.dumps(list(ol.component_names))
            g.attrs["carrier_freq_hz"] = ol.carrier_freq_hz
            g.attrs["code_rate_chips_per_sec"] = ol.code_rate_chips_per_sec
            g.attrs["extras"] = json.dumps(ol.extras, default=str)
            for key, value in (products or {}).get(sat_id, {}).items():
                g.create_dataset(f"products/{key}", data=np.asarray(value))
    return path


def load(path: str | Path) -> tuple[dict, dict, dict]:
    """Return (runs as dicts of arrays, products, provenance)."""
    runs, products = {}, {}
    with h5py.File(path, "r") as f:
        if int(f.attrs.get("format_version", 0)) != FORMAT_VERSION:
            raise ValueError(f"{path}: format version {f.attrs.get('format_version')} "
                             f"is not {FORMAT_VERSION}")
        provenance = json.loads(f.attrs["provenance"])
        for sat_id, g in f.items():
            runs[sat_id] = {name: g[name][()] for name in _ARRAYS}
            runs[sat_id]["model_excess_phase_m"] = (
                g["model_excess_phase_m"][()] if "model_excess_phase_m" in g
                else runs[sat_id]["model_excess_m"])
            runs[sat_id]["component_names"] = json.loads(g.attrs["component_names"])
            runs[sat_id]["carrier_freq_hz"] = float(g.attrs["carrier_freq_hz"])
            if "products" in g:
                products[sat_id] = {k: v[()] for k, v in g["products"].items()}
    return runs, products, provenance
