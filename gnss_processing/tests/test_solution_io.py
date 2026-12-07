"""Tests of utils.solution_io: the per-epoch fixes of notebook 02 (D-128)."""

from __future__ import annotations

import numpy as np
import pytest

from utils import navigation, solution_io
from utils.time_systems import SECONDS_PER_WEEK, bdt_to_gpst


def make_solution(n: int = 5) -> navigation.SolutionSeries:
    """A short solution series near the ARGO site, with one epoch with no fix."""
    pos = np.tile(navigation.geodetic_to_ecef(37.0799, -77.9475, 97.6), (n, 1))
    pos[:, 0] += np.arange(n)  # 1 m a step
    pos[2] = np.nan
    residuals = np.array([[1.0, -1.0, 2.0, -2.0]] * n)
    residuals[1, 3] = np.nan  # one unused satellite
    return navigation.SolutionSeries(
        epoch_uptime_ms=np.arange(n) * 100.0,
        receive_time_s=242_357.0 + np.arange(n) * 0.1,
        position_ecef_m=pos,
        clock_bias_m=np.full(n, 1234.5),
        num_satellites=np.full(n, 4),
        residuals_m=residuals,
        sat_ids=["E04", "E14", "E19", "E21"],
        dop={"pdop": np.full(n, 2.5), "hdop": np.full(n, 1.3), "vdop": np.full(n, 2.1)},
    )


def test_gps_seconds_in_gps_time():
    t = solution_io.gps_seconds(np.array([10.0, 11.0]), 2444, "GPST")
    assert t == pytest.approx(2444 * SECONDS_PER_WEEK + np.array([10.0, 11.0]))


def test_gps_seconds_wrap_into_the_next_week():
    t = solution_io.gps_seconds(np.array([SECONDS_PER_WEEK - 0.5, 0.5]), 2444, "GPST")
    assert t[1] - t[0] == pytest.approx(1.0)


def test_beidou_time_of_week_moves_14_s_and_the_gps_week_stays():
    # Notebook 02 gives a GPS week also for BeiDou (decoded_week adds 1356).
    gps_week = 1088 + 1356
    (t,) = solution_io.gps_seconds(np.array([100.0]), gps_week, "BDT")
    week, tow = bdt_to_gpst(1088, 100.0)
    assert t == pytest.approx(week * SECONDS_PER_WEEK + tow)
    assert t == pytest.approx(gps_week * SECONDS_PER_WEEK + 114.0)


def test_an_old_beidou_file_reads_with_the_right_time(tmp_path):
    import h5py

    path = solution_io.save_solution(tmp_path / "s.h5", make_solution(), week=2445, time_system="BDT",
                                     collect_id="c", experiment_name="e", signal_type_id="BDS_B1C")
    with h5py.File(path, "a") as f:
        f["gps_time_s"][...] = 1356 * SECONDS_PER_WEEK + f["gps_time_s"][()]  # the old fault
    back = solution_io.load_solution(path)
    assert back.gps_time_s[0] == pytest.approx(2445 * SECONDS_PER_WEEK + 242_357.0 + 14.0)


def test_no_week_gives_nan_time():
    assert np.isnan(solution_io.gps_seconds(np.array([1.0]), None, "GPST")).all()


def test_an_unknown_time_system_is_refused():
    with pytest.raises(ValueError, match="time system"):
        solution_io.gps_seconds(np.array([1.0]), 2444, "GLONASST")


def test_residual_rms_ignores_unused_satellites():
    rms = solution_io.residual_rms(np.array([[3.0, 4.0, np.nan], [np.nan, np.nan, np.nan]]))
    assert rms[0] == pytest.approx(np.sqrt(12.5))
    assert np.isnan(rms[1])


def test_geodetic_round_trip_and_nan():
    pos = np.vstack([navigation.geodetic_to_ecef(37.0799, -77.9475, 97.6), [np.nan] * 3])
    lat, lon, h = solution_io.geodetic(pos)
    assert (lat[0], lon[0], h[0]) == pytest.approx((37.0799, -77.9475, 97.6), abs=1e-6)
    assert np.isnan([lat[1], lon[1], h[1]]).all()


def test_save_and_load_round_trip(tmp_path):
    sol = make_solution()
    path = solution_io.solution_path(tmp_path, "rrf2_x", tmp_path / "tracking" / "l1_a1_GAL_E1_0-60s.h5")
    assert path == tmp_path / "navigation" / "rrf2_x" / "l1_a1_GAL_E1_0-60s_solution.h5"
    solution_io.save_solution(path, sol, week=2444, time_system="GPST", collect_id="c",
                              experiment_name="rrf2_x", signal_type_id="GAL_E1")
    back = solution_io.load_solution(path)
    assert back.sat_ids == sol.sat_ids and back.signal_type_id == "GAL_E1"
    assert back.valid.tolist() == [True, True, False, True, True]
    assert back.position_ecef_m[0] == pytest.approx(sol.position_ecef_m[0])
    assert back.latitude_deg[0] == pytest.approx(37.0799, abs=1e-6)
    assert back.residual_rms_m[0] == pytest.approx(np.sqrt(2.5))
    assert set(back.dop) == {"pdop", "hdop", "vdop"}
    assert back.gps_time_s[0] == pytest.approx(2444 * SECONDS_PER_WEEK + 242_357.0)


def test_a_newer_format_is_refused(tmp_path):
    import h5py

    path = solution_io.save_solution(tmp_path / "s.h5", make_solution(), week=2444, time_system="GPST",
                                     collect_id="c", experiment_name="e", signal_type_id="GAL_E1")
    with h5py.File(path, "a") as f:
        f.attrs["format_version"] = solution_io.FORMAT_VERSION + 1
    with pytest.raises(ValueError, match="format version"):
        solution_io.load_solution(path)
