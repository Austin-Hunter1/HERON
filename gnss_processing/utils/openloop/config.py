"""
Load and validate `configs/openloop.yml` (CLAUDE.md rule 5).

The loader checks every key that notebook 03 reads, with its type and its
allowed values, and stops with one message that lists every problem. Values that
are null on purpose until a decision or a measurement exists (lever arms D-091,
flight height D-099, water level D-093) are allowed by `load_config`, and
checked by `require_real_data_values` before a real-data run.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import yaml

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "configs" / "openloop.yml"

CHOICES = {
    ("trajectory", "source"): {"rtklib_pos", "static", "ardupilot_gps_csv"},
    ("trajectory", "rover"): {"here3", "zed_f9p"},
    ("attitude", "source"): {"ardupilot_log", "constant"},
    ("attitude", "message"): {"ATT", "XKF1"},
    ("models", "model_mode"): {"direct_referenced", "absolute"},
    ("models", "orbits"): {"broadcast", "precise"},
    ("models", "specular"): {"image_plane", "iterative_curved"},
    ("models", "geoid"): {"geoid18", "egm2008", "constant", "none"},
    ("models", "ionosphere"): {"nequick_g", "klobuchar", "ionex", "none"},
    ("models", "troposphere"): {"saastamoinen", "gpt3", "none"},
    ("acquisition", "peak_method"): {"parabola", "early_late"},
    ("acquisition", "doppler_method"): {"exact", "posthoc"},   # D-114
    ("acquisition", "tau_hw_update"): {"always", "if_detected", "never"},  # D-115
    ("openloop", "kernel"): {"reference", "lag_outer"},         # D-114
}

NUMBERS = [
    ("openloop", "model_rate_hz"), ("openloop", "coherent_ms"), ("openloop", "lag_step_chips"),
    ("openloop", "workers"),
    ("openloop", "lag_margin_chips"), ("acquisition", "incoherent_blocks"),
    ("acquisition", "p_fa_total"), ("acquisition", "peak_half_spacing_chips"), ("phase", "slip_search"), ("phase", "process_accel_mps2"),
    ("phase", "min_cn0_dbhz"), ("phase", "coherence_window"), ("phase", "coherence_min"),
    ("phase", "gap_bridge", "gap_min_s"), ("phase", "gap_bridge", "window_s"),
    ("phase", "gap_bridge", "poly_degree"), ("phase", "gap_bridge", "max_cycles"),
    ("phase", "gap_bridge", "min_points"),
    ("leakage", "window_blocks"), ("leakage", "min_turns"), ("leakage", "strong_fraction"),
    ("surface", "rms_height_m"), ("models", "geoid_epoch_year"), ("models", "gps_minus_utc_s"),
]

POSITIVE = {("openloop", "model_rate_hz"), ("openloop", "coherent_ms"), ("openloop", "workers"),
            ("openloop", "lag_step_chips"), ("acquisition", "incoherent_blocks"),
            ("acquisition", "peak_half_spacing_chips"),
            ("leakage", "window_blocks"),
            ("phase", "gap_bridge", "gap_min_s"), ("phase", "gap_bridge", "window_s"),
            ("phase", "gap_bridge", "poly_degree"), ("phase", "gap_bridge", "max_cycles"),
            ("phase", "gap_bridge", "min_points")}

# Values that must be whole numbers (they count cycles, epochs or a polynomial degree).
INTEGERS = {("phase", "gap_bridge", "poly_degree"), ("phase", "gap_bridge", "max_cycles"),
            ("phase", "gap_bridge", "min_points")}


def _get(cfg: dict, path: tuple[str, ...]):
    node = cfg
    for key in path:
        if not isinstance(node, dict) or key not in node:
            raise KeyError(".".join(path))
        node = node[key]
    return node


def validate(cfg: dict) -> list[str]:
    """Every problem in `cfg`, as text. Empty when the config is good."""
    problems: list[str] = []
    for path, allowed in CHOICES.items():
        try:
            value = _get(cfg, path)
        except KeyError:
            problems.append(f"missing: {'.'.join(path)}")
            continue
        if value not in allowed:
            problems.append(f"{'.'.join(path)} = {value!r}; allowed: {sorted(allowed)}")
    for path in NUMBERS:
        try:
            value = _get(cfg, path)
        except KeyError:
            problems.append(f"missing: {'.'.join(path)}")
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            problems.append(f"{'.'.join(path)} must be a number, not {value!r}")
        elif path in POSITIVE and value <= 0:
            problems.append(f"{'.'.join(path)} must be > 0, not {value}")
        elif path in INTEGERS and value != int(value):
            problems.append(f"{'.'.join(path)} must be a whole number, not {value}")
    # D-116: the gap bridge is switched on or off on purpose; no default.
    try:
        if not isinstance(_get(cfg, ("phase", "gap_bridge", "enabled")), bool):
            problems.append("phase.gap_bridge.enabled must be true or false")
    except KeyError:
        problems.append("missing: phase.gap_bridge.enabled")
    try:
        p_fa = _get(cfg, ("acquisition", "p_fa_total"))
        if isinstance(p_fa, (int, float)) and not 0 < p_fa < 1:
            problems.append("acquisition.p_fa_total must be in (0, 1)")
        noise = _get(cfg, ("openloop", "noise_lags_chips"))
        if not (isinstance(noise, list) and len(noise) == 2 and noise[0] < noise[1]):
            problems.append("openloop.noise_lags_chips must be [start, stop] with start < stop")
        # D-114: null keeps the D-099 window (to 2 h_max / chip + margin).  A number
        # ends the window there; it must come after the noise lags and after lag 0,
        # where Mode A puts the reflection.
        stop = _get(cfg, ("openloop", "lag_stop_chips"))
        if stop is not None:
            if not isinstance(stop, (int, float)) or isinstance(stop, bool):
                problems.append(f"openloop.lag_stop_chips must be null or a number, not {stop!r}")
            elif stop <= 0 or (isinstance(noise, list) and len(noise) == 2 and stop <= noise[1]):
                problems.append("openloop.lag_stop_chips must be > 0 and after "
                                "openloop.noise_lags_chips")
        for name, ant in _get(cfg, ("antennas",)).items():
            arm = ant.get("lever_arm_b")
            if arm is not None and (not isinstance(arm, list) or len(arm) != 3):
                problems.append(f"antennas.{name}.lever_arm_b must be null or [x, y, z]")
            bore = ant.get("boresight_b")
            if not (isinstance(bore, list) and len(bore) == 3 and np.linalg.norm(bore) > 0):
                problems.append(f"antennas.{name}.boresight_b must be a non-zero [x, y, z]")
        if _get(cfg, ("trajectory", "reference_point")) not in _get(cfg, ("antennas",)):
            problems.append("trajectory.reference_point must name an antenna in 'antennas'")
    except KeyError as exc:
        problems.append(f"missing: {exc.args[0]}")
    traj = cfg.get("trajectory", {})
    if traj.get("source") == "ardupilot_gps_csv":
        ap = traj.get("ardupilot")
        if not isinstance(ap, dict):
            problems.append("trajectory.ardupilot is required when trajectory.source = ardupilot_gps_csv")
        else:
            if ap.get("height") not in ("alt_minus_und", "alt_is_ellipsoidal"):
                problems.append("trajectory.ardupilot.height must be 'alt_minus_und' or 'alt_is_ellipsoidal'")
            for key in ("base_true_geo", "base_used_geo"):
                value = ap.get(key)
                if value is not None and not (isinstance(value, list) and len(value) == 3):
                    problems.append(f"trajectory.ardupilot.{key} must be null or [lat_deg, lon_deg, h_ell_m]")
            if (ap.get("base_true_geo") is None) != (ap.get("base_used_geo") is None):
                problems.append("trajectory.ardupilot: give both base_true_geo and base_used_geo, or neither")
    if cfg.get("models", {}).get("troposphere") == "gpt3" and not cfg["models"].get("gpt3_grid"):
        problems.append("models.gpt3_grid is required when models.troposphere = gpt3")
    if cfg.get("models", {}).get("geoid") == "constant" and cfg.get("surface", {}).get(
            "constant_geoid_n_m") is None:
        problems.append("surface.constant_geoid_n_m is required when models.geoid = constant")
    return problems


def load_config(path: str | Path = DEFAULT_PATH) -> dict:
    """Read and validate the config; raise ValueError that lists every problem."""
    path = Path(path)
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"config file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: not valid YAML: {exc}") from exc
    problems = validate(cfg or {})
    if problems:
        raise ValueError(f"{path}: bad config:\n  - " + "\n  - ".join(problems))
    return cfg


def require_real_data_values(cfg: dict) -> None:
    """
    Stop before a real-data run when a value that has no default is still null:
    the lever arms (D-091), the flight height and mask (D-099), the water level
    (D-093), the trajectory file, and the time base (D-100).
    """
    missing = [f"antennas.{n}.lever_arm_b (D-091)" for n, a in cfg["antennas"].items()
               if a.get("lever_arm_b") is None]
    for path, why in [(("flight", "height_max_m"), "D-099"),
                      (("flight", "elevation_mask_deg"), "D-099"),
                      (("surface", "water_level_m"), "D-093"),
                      (("time", "timebase_file"), "D-100")]:
        if _get(cfg, path) is None:
            missing.append(f"{'.'.join(path)} ({why})")
    if cfg["trajectory"]["source"] == "rtklib_pos" and not cfg["trajectory"].get("path"):
        missing.append("trajectory.path (D-088)")
    if cfg["trajectory"]["source"] == "ardupilot_gps_csv":
        ap = cfg["trajectory"].get("ardupilot") or {}
        if not ap.get("gps_csv"):
            missing.append("trajectory.ardupilot.gps_csv (D-111)")
        if ap.get("height") == "alt_minus_und" and not ap.get("gpa_csv"):
            missing.append("trajectory.ardupilot.gpa_csv (D-111, needed for alt_minus_und)")
    if missing:
        raise ValueError("these values must be set before a real-data run:\n  - "
                         + "\n  - ".join(missing))
