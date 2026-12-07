"""
Tests for `trajectory.read_ardupilot_gps_csv` and its config keys (D-111).

The ArduPilot GPS messages give the autopilot's own (RTK) fixes.  These tests write
small CSV exports with known values and check the time, the height conversion, the
RTK base shift and the quality names.
"""

from __future__ import annotations

import copy

import numpy as np
import pytest

from utils.openloop import config, frames, trajectory

GPS_HEADER = "time_s,utc,I,Status,GMS,GWk,NSats,HDop,Lat,Lng,Alt,Spd,GCrs,VZ,Yaw,U"
GPA_HEADER = "time_s,utc,I,VDop,HAcc,VAcc,SAcc,YAcc,VV,SMS,Delta,Und"
LAT, LON, ALT, UND = 40.0821158, -105.2241861, 1703.75, 21.33


def _write(tmp_path, gms_list, status=5, alt=ALT, und=UND):
    gps = [GPS_HEADER]
    gpa = [GPA_HEADER]
    for k, gms in enumerate(gms_list):
        t = 1000.0 + 0.2 * k
        gps.append(f"{t},x,0,{status},{gms},2445,14,0.8,{LAT},{LON},{alt},0,0,0,0,1")
        gpa.append(f"{t},x,0,1.3,0.01,0.02,0.03,0,1,0,200,{und}")
    gps_path, gpa_path = tmp_path / "GPS.csv", tmp_path / "GPA.csv"
    gps_path.write_text("\n".join(gps) + "\n")
    gpa_path.write_text("\n".join(gpa) + "\n")
    return gps_path, gpa_path


def test_time_is_gps_week_and_milliseconds(tmp_path):
    gps, gpa = _write(tmp_path, [148_676_000, 148_676_200, 148_676_400])
    traj = trajectory.read_ardupilot_gps_csv(gps, height="alt_minus_und", gpa_csv=gpa)
    assert traj.time_gpst_s[0] == pytest.approx(2445 * 604800.0 + 148_676.0)
    assert np.allclose(np.diff(traj.time_gpst_s), 0.2)


def test_height_is_alt_minus_und(tmp_path):
    gps, gpa = _write(tmp_path, [1000, 1200])
    traj = trajectory.read_ardupilot_gps_csv(gps, height="alt_minus_und", gpa_csv=gpa)
    _, _, h = frames.ecef_to_geodetic(traj.position_ecef_m)
    assert h[0] == pytest.approx(ALT - UND, abs=1e-6)
    plain = trajectory.read_ardupilot_gps_csv(gps, height="alt_is_ellipsoidal")
    _, _, h2 = frames.ecef_to_geodetic(plain.position_ecef_m)
    assert h2[0] == pytest.approx(ALT, abs=1e-6)


def test_rtk_base_shift_moves_every_fix_by_the_base_error(tmp_path):
    gps, gpa = _write(tmp_path, [1000, 1200])
    true_base, used_base = (40.08598452, -105.23295971, 1568.794), (40.085989055, -105.2329616, 1570.1668)
    a = trajectory.read_ardupilot_gps_csv(gps, height="alt_minus_und", gpa_csv=gpa)
    b = trajectory.read_ardupilot_gps_csv(gps, height="alt_minus_und", gpa_csv=gpa,
                                          base_true_geo=true_base, base_used_geo=used_base)
    shift = (frames.geodetic_to_ecef(*np.deg2rad(true_base[:2]), true_base[2])
             - frames.geodetic_to_ecef(*np.deg2rad(used_base[:2]), used_base[2]))
    assert np.allclose(b.position_ecef_m - a.position_ecef_m, shift)
    assert 1.0 < np.linalg.norm(shift) < 2.0  # the 2026-11-16 base: about 1.5 m


def test_quality_names_and_mask(tmp_path):
    gps, gpa = _write(tmp_path, [1000, 1200], status=5)
    traj = trajectory.read_ardupilot_gps_csv(gps, height="alt_minus_und", gpa_csv=gpa)
    assert list(traj.quality) == ["float", "float"]
    assert len(traj.mask_quality(("fix",)).time_gpst_s) == 0


def test_repeated_and_unsorted_times_are_cleaned(tmp_path):
    gps, _gpa = _write(tmp_path, [1400, 1000, 1200, 1200])
    traj = trajectory.read_ardupilot_gps_csv(gps, height="alt_is_ellipsoidal")
    assert np.all(np.diff(traj.time_gpst_s) > 0) and len(traj.time_gpst_s) == 3


def test_bad_inputs_raise(tmp_path):
    gps, _gpa = _write(tmp_path, [1000, 1200])
    with pytest.raises(ValueError, match="needs gpa_csv"):
        trajectory.read_ardupilot_gps_csv(gps, height="alt_minus_und")
    with pytest.raises(ValueError, match="allowed"):
        trajectory.read_ardupilot_gps_csv(gps, height="msl")
    with pytest.raises(ValueError, match="both"):
        trajectory.read_ardupilot_gps_csv(gps, height="alt_is_ellipsoidal", base_true_geo=(0.0, 0.0, 0.0))


def test_config_checks_the_ardupilot_source():
    cfg = config.load_config()
    cfg = copy.deepcopy(cfg)
    cfg["trajectory"]["source"] = "ardupilot_gps_csv"
    assert config.validate(cfg) == []
    cfg["trajectory"]["ardupilot"]["height"] = "msl"
    cfg["trajectory"]["ardupilot"]["base_true_geo"] = [1.0, 2.0, 3.0]
    problems = " ".join(config.validate(cfg))
    assert "height" in problems and "give both" in problems


# ----- Time base from a notebook 02 solution (D-111) --------------------------------

def _solution(drift=1.86e-6, t0=148_694.766, rx0=148_698.0 + 0.075, n=1200):
    """A clock solution whose true GPS time is t0 at uptime 0 and runs at (1 - drift)."""
    from utils.openloop import timebase

    u = np.arange(n) * 100.0 + 3.0
    t_true = t0 + u * 1e-3 * (1.0 - drift)
    rx = rx0 + u * 1e-3                       # notebook 02's nominal receive time
    b = timebase.C * (rx - t_true)            # pseudorange = range + b
    return u, rx, b


def test_time_base_recovers_the_true_time_and_the_drift(tmp_path):
    from utils.openloop import timebase

    u, rx, b = _solution()
    tb = timebase.from_navigation_solution(u, rx, b, np.ones_like(u, bool), week=2445)
    assert tb.clock_drift_s_per_s == pytest.approx(1.86e-6, abs=1e-12)
    for uu in (3.0, 50_003.0, 119_903.0):
        assert tb.gpst(uu) == pytest.approx(2445 * 604800.0 + 148_694.766 + uu * 1e-3 * (1 - 1.86e-6), abs=1e-9)
    back = timebase.load_timebase(timebase.save_timebase(tmp_path / "tb.yml", tb, notes={"from": "test"}))
    assert back.gpst(77_777.0) == pytest.approx(tb.gpst(77_777.0), abs=1e-9)


def test_time_base_skips_invalid_epochs_and_moves_bdt_to_gpst():
    from utils.openloop import timebase

    u, rx, b = _solution()
    valid = np.ones_like(u, bool)
    b_bad = b.copy()
    b_bad[:5] += 3e5  # five wild epochs, marked invalid
    valid[:5] = False
    tb = timebase.from_navigation_solution(u, rx, b_bad, valid, week=2445)
    ref = timebase.from_navigation_solution(u, rx, b, np.ones_like(u, bool), week=2445)
    assert tb.gpst(60_000.0) == pytest.approx(ref.gpst(60_000.0), abs=1e-9)
    bdt = timebase.from_navigation_solution(u, rx - 14.0, b, valid, week=2445, time_system="BDT")
    assert bdt.gpst(60_000.0) == pytest.approx(ref.gpst(60_000.0), abs=1e-9)
    with pytest.raises(ValueError, match="fewer than two"):
        timebase.from_navigation_solution(u, rx, b, np.zeros_like(u, bool), week=2445)


def test_attitude_reads_a_time_s_export(tmp_path):
    """The 2026-11-16 export has time_s (seconds), not TimeUS; the tie must be the same."""
    from utils.openloop import attitude

    gps = tmp_path / "GPS.csv"
    att = tmp_path / "ATT.csv"
    gps.write_text(GPS_HEADER + "\n" + "\n".join(
        f"{100.0 + k},x,0,5,{148_000_000 + 1000 * k},2445,14,0.8,{LAT},{LON},{ALT},0,0,0,0,1" for k in range(5)) + "\n")
    att.write_text("time_s,utc,DesRoll,Roll,DesPitch,Pitch,DesYaw,Yaw,ErrRP,ErrYaw,AEKF\n"
                   "101.5,x,0,1.0,0,2.0,0,90.0,0,0,3\n102.5,x,0,1.0,0,2.0,0,91.0,0,0,3\n")
    a = attitude.read_ardupilot_csv(att, gps)
    assert a.time_gpst_s[0] == pytest.approx(2445 * 604800.0 + 148_001.5, abs=1e-6)
