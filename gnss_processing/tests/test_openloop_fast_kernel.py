"""
Tests for the open-loop speed-ups of D-114.

- `fast_correlation.correlate_lag_outer` must give the same sums as the reference
  kernel (`bpsk_correlation.correlate__multicomponent`) for the L5-band signals.
- `correlator.run_open_loop` with `kernel="lag_outer"` must give the same waveforms.
- `doppler_method="posthoc"` must give the exact Doppler bins to within the in-block
  smearing, sinc(df T).
- `lag_window_for_height(stop_chips=...)` and the new config keys.
"""

from __future__ import annotations

import copy

import numpy as np
import pytest
from utils.bpsk_correlation import correlate__multicomponent
from utils.openloop import config, correlator, synthetic
from utils.openloop.fast_correlation import correlate_lag_outer
from utils.signal_interfaces import BdsB1C, BdsB2a, GalE5a, GpsL1CA, GpsL5

from .test_openloop import _setup

FS = 15e6  # the 2026-11-16 payload rate (D-106)


def _both(sig, bins, code_phase_chips, n=15_000, seed=1):
    """Run the reference and the fast kernel on one noise block; return both outputs."""
    rng = np.random.default_rng(seed)
    x = (rng.standard_normal(n) + 1j * rng.standard_normal(n)).astype(np.complex64)
    rate = sig.tracking_code_rate_chips_per_sec * (1.0 + 300.0 / sig.carrier_freq_hz)
    ref = np.zeros((len(bins), sig.code_set.num_components), np.complex64)
    new = np.zeros_like(ref)
    args = (x, FS, 0.37, 1234.5, sig.code_set, rate, code_phase_chips, np.asarray(bins, float))
    correlate__multicomponent(*args, ref)
    correlate_lag_outer(*args, new)
    return ref, new


@pytest.mark.parametrize("sig", [GpsL5(26), GalE5a(23), BdsB2a(23)], ids=lambda s: type(s).__name__)
@pytest.mark.parametrize("step", [0.1, 0.05, 0.037])
def test_fast_kernel_matches_reference(sig, step):
    bins = -np.arange(-8.0, 2.0 + 1e-9, step)
    ref, new = _both(sig, bins, 4567.891)
    assert np.abs(new - ref).max() <= 1e-4 * np.abs(ref).max()


def test_fast_kernel_matches_reference_across_the_code_wrap():
    """A phase near 0 puts the late bins on negative chip indices (the previous code period)."""
    sig = GpsL5(9)
    bins = np.array([-3.3, -0.05, 0.0, 0.02, 0.7, 5.5])
    ref, new = _both(sig, bins, 0.013)
    assert np.abs(new - ref).max() <= 1e-4 * np.abs(ref).max()


def test_fast_kernel_accumulates_like_the_reference():
    """The kernels add into `output`; a second call must double it."""
    sig = GalE5a(5)
    rng = np.random.default_rng(4)
    x = (rng.standard_normal(3000) + 1j * rng.standard_normal(3000)).astype(np.complex64)
    out = np.zeros((3, 2), np.complex64)
    args = (x, FS, 0.0, 10.0, sig.code_set, 10.23e6, 100.0, np.array([-1.0, 0.0, 1.0]))
    correlate_lag_outer(*args, out)
    once = out.copy()
    correlate_lag_outer(*args, out)
    assert np.allclose(out, 2 * once, rtol=1e-6)


def test_fast_kernel_rejects_a_subcarrier_signal():
    sig = BdsB1C(19)
    out = np.zeros((1, sig.code_set.num_components), np.complex64)
    with pytest.raises(ValueError, match="reference kernel"):
        correlate_lag_outer(np.zeros(100, np.complex64), FS, 0.0, 0.0, sig.code_set, 1.023e6, 0.0,
                            np.array([0.0]), out)


def _l1_run(**kwargs):
    sig = GpsL1CA(11)
    world = synthetic.SyntheticWorld()
    _, nad, _, _, m = _setup(sig, world, fs=4e6, duration=0.1, reflection_amplitude=0.5,
                             nadir_noise_sigma=0.3, seed=2)
    return correlator.run_open_loop(nad, samp_rate=4e6, start_uptime_ms=0.0, signal=sig, model=m,
                                    lags_chips=correlator.lag_grid(-3, 2, 0.1), **kwargs)


def test_run_open_loop_lag_outer_equals_reference():
    a = _l1_run(kernel="reference")
    b = _l1_run(kernel="lag_outer", workers=3)
    assert np.abs(b.waveforms - a.waveforms).max() <= 1e-4 * np.abs(a.waveforms).max()


def test_posthoc_doppler_bins_match_exact_bins():
    offsets = np.array([-100.0, -40.0, 0.0, 60.0, 100.0])
    exact = _l1_run(doppler_offsets_hz=offsets, doppler_method="exact")
    post = _l1_run(doppler_offsets_hz=offsets, doppler_method="posthoc", kernel="lag_outer")
    peak = np.abs(exact.waveforms).max()
    # The bins differ only by the in-block smearing: 1 - sinc(100 Hz * 1 ms) = 1.6 %.
    assert np.abs(post.waveforms - exact.waveforms).max() <= 0.03 * peak
    # The model bin is the same correlation in both methods.
    assert np.abs(post.waveforms[:, 2] - exact.waveforms[:, 2]).max() <= 1e-4 * peak


def test_unknown_kernel_or_doppler_method_stops():
    with pytest.raises(ValueError, match="kernel"):
        _l1_run(kernel="fft")
    with pytest.raises(ValueError, match="doppler_method"):
        _l1_run(doppler_method="fast")


def test_lag_window_stop_overrides_the_height():
    full = correlator.lag_window_for_height(140.0, 29.3, 1.0, 0.1, (-8.0, -6.0))
    short = correlator.lag_window_for_height(140.0, 29.3, 1.0, 0.1, (-8.0, -6.0), stop_chips=2.0)
    assert full[-1] > 10.0
    assert short[0] == pytest.approx(-8.0) and short[-1] == pytest.approx(2.0) and len(short) == 101


def test_config_checks_the_speed_keys():
    cfg = copy.deepcopy(config.load_config())
    assert config.validate(cfg) == []
    cfg["openloop"]["kernel"] = "fft"
    cfg["acquisition"]["doppler_method"] = "fast"
    cfg["openloop"]["lag_stop_chips"] = -5.0
    problems = " ".join(config.validate(cfg))
    for key in ("openloop.kernel", "doppler_method", "lag_stop_chips"):
        assert key in problems
    del cfg["openloop"]["lag_stop_chips"]
    assert "missing: openloop.lag_stop_chips" in config.validate(cfg)


def test_config_checks_tau_hw_update():
    """D-115: the delay-map tau_hw step is always | if_detected | never."""
    cfg = copy.deepcopy(config.load_config())
    assert cfg["acquisition"]["tau_hw_update"] == "if_detected"
    cfg["acquisition"]["tau_hw_update"] = "sometimes"
    assert any("tau_hw_update" in p for p in config.validate(cfg))
