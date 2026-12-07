"""
Galileo E1 acquisition and tracking on synthetic signals (Phase P2 of `docs/GAL_E1_PORT_PLAN.md`).

E1 is data E1-B and pilot E1-C on one carrier phase, both CBOC at 1.023 Mcps with a 4 ms
primary period.  The pilot has the 25-chip CS25 overlay (100 ms).  The receiver models the
BOC(1,1) part by default (narrow band, D-125) and both parts with `boc61=True`.

The fixture `synthetic.generate_e1_samples` is written straight from ICD Eq. 12, with its own
subcarrier and its own composite minus sign, so these tests compare two separate statements
of the ICD.  The structure follows `test_b1c.py`.
"""

from __future__ import annotations

import warnings
from dataclasses import replace

import numpy as np
import pytest

from utils import (
    bpsk_acquisition,
    gal_e1,
    sample_streaming,
    secondary_code,
    tracking_channel,
)
from utils.bpsk_correlation import correlate__multicomponent
from utils.code_components import build_code_set
from utils.nav import symbols
from utils.signal_interfaces import (
    ACQUISITION_POLICIES,
    SIGNALS,
    TRACKING_POLICIES,
    GalE1,
    LinkId,
    SignalOptions,
    acquisition_code,
    acquisition_resolves_overlay_phase,
    build_acquisition_code_params,
    build_signals,
    coherent_duration_target_ms,
    create_tracking_channels,
    policy_for,
)

from . import synthetic

# The BOC(1,1) lobes need about 4 Msps; 8 Msps is the rate of the B1C tests.
SAMP_RATE = 8_000_000
PRN = 11
SIGNAL_ID = f"E{PRN:02d}"
SEED_DOPPLER_HZ = 1500.0
SEED_CODE_PHASE_MS = 1.37
CHIPS_PER_MS = gal_e1.CODE_RATE_CHIPS_PER_SEC * 1e-3


@pytest.fixture(scope="module")
def definition():
    return build_signals(GalE1, prns=[PRN])[SIGNAL_ID]


def _correlate(samples, code_set, code_phase_chips, bins, doppler=0.0, rate=SAMP_RATE):
    out = np.zeros((len(bins), code_set.num_components), dtype=np.complex64)
    correlate__multicomponent(
        samples, rate, 0.0, doppler, code_set,
        gal_e1.CODE_RATE_CHIPS_PER_SEC, code_phase_chips,
        np.asarray(bins, dtype=np.float64), out,
    )
    return out


def _clean(duration_sec=4e-3, **kwargs):
    """One noiseless stretch at zero Doppler and zero code phase."""
    args = {
        "prn": PRN, "start_sec": 0.0, "duration_sec": duration_sec, "samp_rate": SAMP_RATE,
        "doppler_hz": 0.0, "code_phase_ms": 0.0, "nav_bits": False, "overlay": False,
    }
    args.update(kwargs)
    return synthetic.generate_e1_samples(**args)


# --------------------------------------------------------------------------
# Signal definition and policies
# --------------------------------------------------------------------------

def test_the_signal_is_registered_with_the_heron_names():
    assert SIGNALS["GAL_E1"] is GalE1
    assert GalE1.link.id is LinkId.L1
    assert GalE1(PRN).signal_id == SIGNAL_ID
    assert GalE1.default_prns == tuple(range(1, 37))
    assert GalE1.primary_period_ms == 4


def test_the_narrow_band_components_are_e1b_then_e1c(definition):
    components = definition.code_set.components
    assert [c.name for c in components] == ["E1B", "E1C"]
    data, pilot = components
    assert data.symbol_period_ms == 4 and data.overlay is None
    assert pilot.symbol_period_ms is None
    assert "".join("1" if c < 0 else "0" for c in pilot.overlay) == "0011100000001010110110010"
    # The E1-C replica carries the composite minus sign of ICD Eq. 12.
    assert np.array_equal(pilot.sequence, -gal_e1.generate_pilot_code(PRN))
    assert np.array_equal(data.sequence, gal_e1.generate_data_code(PRN))
    for component in components:
        assert component.subcarrier.rate_hz == gal_e1.BOC11_SUBCARRIER_RATE_HZ
        assert component.power_weight == pytest.approx(5 / 11)


def test_the_wide_band_variant_adds_both_boc61_parts():
    wide = GalE1.with_options(SignalOptions(boc61=True))
    assert wide.policy_key() == "GAL_E1:wb"
    components = wide(PRN).code_set.components
    assert [c.name for c in components] == ["E1B", "E1C", "E1B61", "E1C61"]
    assert sum(c.power_weight for c in components) == pytest.approx(1.0)
    # Eq. 12: +beta on E1-B, and -(-beta) = +beta on E1-C.
    assert np.array_equal(components[2].sequence, gal_e1.generate_data_code(PRN))
    assert np.array_equal(components[3].sequence, gal_e1.generate_pilot_code(PRN))
    assert components[3].overlay is not None
    assert policy_for(TRACKING_POLICIES, wide).discriminator_policy.code_components == (0, 1, 2, 3)


def test_acquisition_policy_uses_the_pilot_without_the_overlay(definition):
    policy = ACQUISITION_POLICIES["GAL_E1"]
    assert policy.component_name == "E1C"
    assert policy.include_overlay is False
    assert policy.ambiguous_component is None
    assert len(acquisition_code(GalE1, definition)) == gal_e1.PRIMARY_CODE_LENGTH
    assert acquisition_resolves_overlay_phase(GalE1, definition) is False


def test_tracking_policy_runs_carrier_on_the_pilot_and_delay_on_both():
    policy = TRACKING_POLICIES["GAL_E1"]
    for loop, costas in ((policy.discriminator_policy, True), (policy.synced_discriminator_policy, False)):
        assert loop.carrier_component == 1
        assert loop.code_components == (0, 1)
        assert loop.costas is costas


def test_the_data_symbol_caps_coherent_integration_at_4_ms(definition):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        assert coherent_duration_target_ms(GalE1, definition, 20) == 4


# --------------------------------------------------------------------------
# Signal structure, seen through the correlator
# --------------------------------------------------------------------------

def test_aligned_replica_recovers_both_components_in_phase_with_the_icd_sign(definition):
    """Fixture (ICD Eq. 12) and receiver agree on BOC phase, power and the E1-C sign."""
    samples = _clean()
    out = _correlate(samples, definition.code_set, 0.0, [0.0])[0]
    n = len(samples)
    # Each component: amplitude alpha / sqrt 2 of the unit-power total.
    expected = gal_e1.CBOC_ALPHA / np.sqrt(2.0) * n
    assert np.abs(out[0]) == pytest.approx(expected, rel=0.03)
    assert np.abs(out[1]) == pytest.approx(expected, rel=0.03)
    # Both on the real axis and both positive: the data symbol (+1 here) has the ICD sign
    # when the carrier reference is the pilot.
    assert out[0].real > 0.95 * np.abs(out[0])
    assert out[1].real > 0.95 * np.abs(out[1])


def test_a_bpsk_replica_puts_the_peak_half_a_chip_off(definition):
    """
    The defect of the first Gal-E1 version: no subcarrier on the replica.  Against sine
    BOC(1,1) a BPSK replica has a null at zero lag and its peaks at about +/-0.5 chip, so a
    delay loop on it tracks the wrong delay.  The BOC replica peaks at zero lag.
    """
    bpsk = build_code_set(
        [replace(c, subcarrier=None) for c in definition.code_set.components],
        chip_rate_hz=gal_e1.CODE_RATE_CHIPS_PER_SEC,
    )
    lags = np.linspace(-1.0, 1.0, 41)
    samples = _clean()
    boc = np.abs(_correlate(samples, definition.code_set, 0.0, lags)[:, 1])
    flat = np.abs(_correlate(samples, bpsk, 0.0, lags)[:, 1])
    assert abs(lags[np.argmax(boc)]) < 0.06
    assert abs(abs(lags[np.argmax(flat)]) - 0.5) < 0.1
    assert flat[20] < 0.2 * boc[20]  # lag 0


def test_components_do_not_leak_into_other_satellites(definition):
    samples = _clean()
    right = _correlate(samples, definition.code_set, 0.0, [0.0])[0]
    other = build_signals(GalE1, prns=[19])["E19"]
    wrong = _correlate(samples, other.code_set, 0.0, [0.0])[0]
    assert np.abs(wrong).max() < 0.1 * np.abs(right).max()


def test_the_unmodelled_boc61_part_costs_about_0_4_db(definition):
    """At 25 Msps the BOC(6,1) part is in the signal; the narrow replica loses 1/11 of the power."""
    rate = 25_000_000
    samples = _clean(samp_rate=rate, include_boc61=True)
    narrow = _correlate(samples, definition.code_set, 0.0, [0.0], rate=rate)[0]
    wide_def = GalE1.with_options(SignalOptions(boc61=True))(PRN)
    wide = _correlate(samples, wide_def.code_set, 0.0, [0.0], rate=rate)[0]
    n = len(samples)
    assert np.abs(narrow[1]) == pytest.approx(gal_e1.CBOC_ALPHA / np.sqrt(2.0) * n, rel=0.03)
    assert np.abs(wide[3]) == pytest.approx(gal_e1.CBOC_BETA / np.sqrt(2.0) * n, rel=0.05)
    # The wide-band parts add in phase with the narrow ones (the signs of Eq. 12).
    assert (wide[2] / wide[0]).real > 0 and (wide[3] / wide[1]).real > 0


# --------------------------------------------------------------------------
# Acquisition
# --------------------------------------------------------------------------

def _acquisition_config(fine_search=None):
    """Pilot only, a 4 ms replica (one primary period), four blocks summed."""
    return bpsk_acquisition.AcquisitionConfiguration(
        coherent_duration_replica_ms=4, num_blocks=4, sample_rate=SAMP_RATE,
        min_search_doppler_hz=-5000.0, max_search_doppler_hz=5000.0, fine_search=fine_search,
    )


def _acquire(doppler_hz, code_phase_ms, prn=PRN, noise_sigma=3.0, seed=0, config=None, samples=None):
    definitions = build_signals(GalE1, prns=[prn])
    config = config or _acquisition_config(bpsk_acquisition.FineSearchParameters())
    if samples is None:
        samples = synthetic.generate_e1_samples(
            prn=PRN, start_sec=0.0, duration_sec=config.acq_total_duration_ms * 1e-3,
            samp_rate=SAMP_RATE, doppler_hz=doppler_hz, code_phase_ms=code_phase_ms,
            noise_sigma=noise_sigma, rng=np.random.default_rng(seed),
        )
    results = bpsk_acquisition.run_acquisition(
        sample_block=samples, sample_block_uptime_epoch_ms=0.0, acq_config=config,
        code_parameters=build_acquisition_code_params(GalE1, definitions),
        prob_false_alarm_total=1e-6, noise_var_method="abscorrvar",
    )
    return results[f"E{prn:02d}"]


def test_acquisition_detects_and_locates_the_signal():
    result = _acquire(1234.0, 1.37)
    assert result.signal_detected
    assert result.acq_code_phase_seconds * 1e3 == pytest.approx(1.37, abs=2e-3 / SAMP_RATE * 1e3 + 1e-6)
    # A 4 ms replica gives 250 Hz bins; the fine search narrows them.
    assert result.acq_doppler_hz == pytest.approx(1234.0, abs=125.0)


@pytest.mark.parametrize("code_phase_ms", [0.0, 2.0, 3.95])
def test_acquisition_finds_any_code_phase_within_the_period(code_phase_ms):
    result = _acquire(-2750.0, code_phase_ms, seed=2)
    assert result.signal_detected
    error = abs(result.acq_code_phase_seconds * 1e3 - code_phase_ms)
    assert min(error, abs(error - 4.0)) < 0.01


def test_acquisition_rejects_an_absent_satellite():
    config = _acquisition_config()
    samples = synthetic.generate_e1_samples(
        prn=PRN, start_sec=0.0, duration_sec=config.acq_total_duration_ms * 1e-3,
        samp_rate=SAMP_RATE, doppler_hz=800.0, code_phase_ms=2.2,
        noise_sigma=6.0, rng=np.random.default_rng(3),
    )
    present = _acquire(0.0, 0.0, config=config, samples=samples)
    absent = _acquire(0.0, 0.0, prn=19, config=config, samples=samples)
    assert present.signal_detected
    assert not absent.signal_detected
    assert present.normalized_peak_value > 5 * absent.normalized_peak_value


@pytest.mark.parametrize("offset", [0, 1, 13, 24])
def test_the_default_search_finds_the_cs25_offset(offset):
    overlay = gal_e1.pilot_secondary_code()
    rng = np.random.default_rng(offset)
    prompts = overlay[(np.arange(100) + offset) % 25] * (1.0 + 0.0j) + rng.normal(0.0, 0.5, 100)
    found, confidence = secondary_code.brute_force_search(prompts, overlay)
    assert found == offset
    assert confidence > 2.0


# --------------------------------------------------------------------------
# Acquisition handing off to tracking
# --------------------------------------------------------------------------

def _loop_params():
    return tracking_channel.TrackingLoopParameters(
        DLL_bandwidth_hz=0.5, PLL_bandwidth_hz=20.0, FLL_bandwidth_hz=50.0,
        coherent_duration_ms=4, EPL_chip_spacing=0.5,
    )


def _double_estimator_loop_params():
    """The loops notebook 01 uses for E1 (as for B1C, D-070): code loop plus subcarrier loop."""
    return tracking_channel.TrackingLoopParameters(
        DLL_bandwidth_hz=0.5, PLL_bandwidth_hz=20.0, FLL_bandwidth_hz=50.0,
        coherent_duration_ms=4, EPL_chip_spacing=0.5,
        subcarrier_bandwidth_hz=2.0, subcarrier_chip_spacing=0.1,
    )


def _acquire_and_track(noise_sigma=2.0, buffers=30, buffer_ms=100, seed=4, nav_bits=True,
                       loop_params=None):
    """Acquire, seed a channel from the result, and track `buffers` buffers."""
    definitions = build_signals(GalE1, prns=[PRN])
    config = _acquisition_config(bpsk_acquisition.FineSearchParameters())
    rng = np.random.default_rng(seed)
    kwargs = {
        "prn": PRN, "samp_rate": SAMP_RATE, "doppler_hz": SEED_DOPPLER_HZ,
        "code_phase_ms": SEED_CODE_PHASE_MS, "noise_sigma": noise_sigma, "nav_bits": nav_bits,
    }
    acq = bpsk_acquisition.run_acquisition(
        sample_block=synthetic.generate_e1_samples(
            start_sec=0.0, duration_sec=config.acq_total_duration_ms * 1e-3, rng=rng, **kwargs
        ),
        sample_block_uptime_epoch_ms=0.0, acq_config=config,
        code_parameters=build_acquisition_code_params(GalE1, definitions),
        prob_false_alarm_total=1e-6, noise_var_method="abscorrvar",
    )[SIGNAL_ID]
    assert acq.signal_detected
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        adapter = create_tracking_channels(
            GalE1, signals=definitions, acquisition_results={SIGNAL_ID: acq},
            tracking_signal_ids=[SIGNAL_ID], loop_params=loop_params or _loop_params(),
            output_capacity=6000,
        )[SIGNAL_ID]
    for i in range(buffers):
        adapter.process_sample_buffer(sample_streaming.SampleBuffer(
            samples=synthetic.generate_e1_samples(
                start_sec=i * buffer_ms * 1e-3, duration_sec=buffer_ms * 1e-3, rng=rng, **kwargs),
            start_uptime_ms=i * buffer_ms, samp_rate=SAMP_RATE))
    return adapter


@pytest.fixture(scope="module")
def tracked():
    """One acquire-and-track run shared by the tests below."""
    return _acquire_and_track()


def test_the_channel_finds_the_cs25_overlay_itself(tracked):
    sync = tracked.channel.overlay_sync
    assert sync.synced, "the pilot overlay never locked"
    assert sync.period == 25


def test_tracking_converges_and_locks(tracked):
    outputs = tracked.outputs
    count = outputs.output_index
    assert abs(outputs.doppler_freq_hz[count - 1] - SEED_DOPPLER_HZ) < 5.0
    assert tracked.channel.loop_state.mode is tracking_channel.TrackingLoopMode.PLL


def test_the_delay_loop_sits_on_the_main_peak():
    """With no noise the code phase is the truth within 0.02 chip (not 0.5 chip off)."""
    adapter = _acquire_and_track(noise_sigma=0.0, buffers=12)
    outputs = adapter.outputs
    count = outputs.output_index
    code_phase = np.asarray(outputs.code_phase_ms[:count])
    uptime = np.asarray(outputs.uptime_epoch_ms[:count])
    truth = SEED_CODE_PHASE_MS + uptime * (1.0 + SEED_DOPPLER_HZ / gal_e1.CARRIER_FREQ_HZ)
    assert np.abs((code_phase[-20:] - truth[-20:]) * CHIPS_PER_MS).max() < 0.02
    # Equal power: the data and pilot prompts have the same size.
    tail = slice(count - 15, count)
    ratio = np.abs(outputs.prompt_corr[tail, 0]).mean() / np.abs(outputs.prompt_corr[tail, 1]).mean()
    assert ratio == pytest.approx(1.0, rel=0.05)


def test_the_boc_discriminator_of_notebook_01_tracks_e1_on_the_main_peak():
    """
    Notebook 01 runs E1 with the double estimator (code loop and subcarrier loop), as B1C:
    one 0.5 chip loop on BOC(1,1) lost about 11 dB on real B1C data (D-070).
    """
    adapter = _acquire_and_track(noise_sigma=0.0, buffers=14, loop_params=_double_estimator_loop_params())
    assert adapter.channel.signal_params.subcarrier_ambiguity_chips == 0.5
    outputs = adapter.outputs
    count = outputs.output_index
    assert outputs.tap_layout.tracks_subcarrier
    code_phase = np.asarray(outputs.code_phase_ms[:count])
    uptime = np.asarray(outputs.uptime_epoch_ms[:count])
    truth = SEED_CODE_PHASE_MS + uptime * (1.0 + SEED_DOPPLER_HZ / gal_e1.CARRIER_FREQ_HZ)
    assert np.abs((code_phase[-20:] - truth[-20:]) * CHIPS_PER_MS).max() < 0.02
    assert np.abs(np.asarray(outputs.subcarrier_offset_chips[count - 20:count])).max() < 0.02
    assert adapter.channel.overlay_sync.synced
    assert adapter.channel.loop_state.mode is tracking_channel.TrackingLoopMode.PLL


def test_the_e1b_symbols_come_out_with_the_icd_sign():
    """Track a known random symbol sequence; `symbols.extract` must give it back unchanged."""
    truth = np.where(np.random.default_rng(1).integers(0, 2, 750) == 1, -1.0, 1.0)
    adapter = _acquire_and_track(noise_sigma=0.0, buffers=20, nav_bits=truth)
    stream = symbols.extract(adapter.outputs, "GAL_E1")
    assert stream.epochs_per_symbol == 1
    assert stream.symbol_period_ms == 4
    assert stream.data_in_quadrature is False
    assert len(stream.values) > 100
    assert np.abs(stream.values.real).mean() > 10 * np.abs(stream.values.imag).mean()
    settling = 5
    hard = np.sign(stream.soft)[settling:]
    first_symbol = round(stream.code_phase_ms[settling] / gal_e1.DATA_SYMBOL_PERIOD_MS)
    expected = truth[(first_symbol + np.arange(len(hard))) % len(truth)]
    # The CS25 sync fixes the pilot sign, and the E1-C replica carries the Eq. 12 sign, so
    # there is no 180 degree ambiguity left in the data.
    assert np.mean(hard == expected) == 1.0


def test_the_wide_band_variant_locks_on_a_full_cboc_signal():
    rate = 25_000_000
    wide = GalE1.with_options(SignalOptions(boc61=True))
    definitions = build_signals(wide, prns=[PRN])
    config = bpsk_acquisition.AcquisitionConfiguration(
        coherent_duration_replica_ms=4, num_blocks=4, sample_rate=rate,
        min_search_doppler_hz=-3000.0, max_search_doppler_hz=3000.0,
        fine_search=bpsk_acquisition.FineSearchParameters(),
    )
    rng = np.random.default_rng(5)
    kwargs = {
        "prn": PRN, "samp_rate": rate, "doppler_hz": SEED_DOPPLER_HZ, "code_phase_ms": SEED_CODE_PHASE_MS,
        "noise_sigma": 4.0, "include_boc61": True,
    }
    acq = bpsk_acquisition.run_acquisition(
        sample_block=synthetic.generate_e1_samples(
            start_sec=0.0, duration_sec=config.acq_total_duration_ms * 1e-3, rng=rng, **kwargs),
        sample_block_uptime_epoch_ms=0.0, acq_config=config,
        code_parameters=build_acquisition_code_params(wide, definitions),
        prob_false_alarm_total=1e-6, noise_var_method="abscorrvar",
    )[SIGNAL_ID]
    assert acq.signal_detected
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        adapter = create_tracking_channels(
            wide, signals=definitions, acquisition_results={SIGNAL_ID: acq},
            tracking_signal_ids=[SIGNAL_ID], loop_params=_loop_params(), output_capacity=3000,
        )[SIGNAL_ID]
    for i in range(10):
        adapter.process_sample_buffer(sample_streaming.SampleBuffer(
            samples=synthetic.generate_e1_samples(start_sec=i * 0.1, duration_sec=0.1, rng=rng, **kwargs),
            start_uptime_ms=i * 100.0, samp_rate=rate))
    count = adapter.outputs.output_index
    assert adapter.channel.loop_state.mode is tracking_channel.TrackingLoopMode.PLL
    assert abs(adapter.outputs.doppler_freq_hz[count - 1] - SEED_DOPPLER_HZ) < 5.0


# --------------------------------------------------------------------------
# Tables that other modules keep per signal type
# --------------------------------------------------------------------------

def test_symbol_tables_describe_e1():
    signal = GalE1(PRN)
    data_component = signal.code_set.components[symbols.DATA_COMPONENT["GAL_E1"]]
    assert data_component.name == "E1B"
    assert data_component.symbol_period_ms == symbols.SYMBOL_PERIOD_MS["GAL_E1"] == 4
    assert symbols.NEEDS_BIT_SYNC["GAL_E1"] is False
    assert symbols.HAS_OVERLAY["GAL_E1"] is True
    carrier = TRACKING_POLICIES["GAL_E1"].discriminator_policy.carrier_component
    assert symbols.DATA_IN_QUADRATURE["GAL_E1"] is (
        signal.code_set.components[carrier].branch != data_component.branch
    )
