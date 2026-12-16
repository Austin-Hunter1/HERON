"""
Galileo E1 through notebook 02 (Phase P5 of `docs/GAL_E1_PORT_PLAN.md`, D-125).

The tests follow the E5a ones in `test_nav_fnav.py`: the I/NAV words are built by the
encoder of `utils.nav.inav` (Phase P4), so the decoder, the time anchor, the group delay
and the position fix are checked against values that the test sets itself.  The last
test tracks a synthetic E1 signal that carries one encoded I/NAV page and forms
pseudoranges from it, as notebook 02 does.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from utils import gal_e1, multi_signal
from utils import navigation as nav
from utils import observables as obs
from utils.nav import inav
from utils.nav import symbols as nav_symbols
from utils.nav.ephemeris import SPEED_OF_LIGHT, GalEphemeris

from .test_e1 import (
    CHIPS_PER_MS,
    SEED_CODE_PHASE_MS,
    SEED_DOPPLER_HZ,
    SIGNAL_ID,
    _acquire_and_track,
    _double_estimator_loop_params,
)
from .test_navigation import REFERENCE_ECEF, TOE, visible_constellation
from .test_navigation_multisystem import RECEIVER_BIAS_M, _transit_solution

C = SPEED_OF_LIGHT
LEAD = 137  # random symbols in front of the first page, so that the sync search has work
UPTIME_0_MS = 500.0
CODE_PHASE_0_MS = 900.0
GST_WEEK = 1250
BGD_E1E5A_S = 3e-9
BGD_E1E5B_S = 5e-9


# --- helpers ------------------------------------------------------------------------

def _stream_of(words, lead=LEAD, sign=1.0, seed=0):
    """
    An E1-B `SymbolStream` with one nominal page per word, after `lead` noise symbols.

    E1-B data is in phase with the pilot (not in quadrature as on E5a), one symbol per
    4 ms primary period, as `symbols.extract(outputs, "GAL_E1")` gives it.
    """
    rng = np.random.default_rng(seed)
    soft = np.concatenate(
        [rng.normal(0, 1, lead)]
        + [inav.soft_symbols(inav.encode_page(*inav.build_page(w))) for w in words]
    )
    soft = sign * soft
    period = inav.SYMBOL_PERIOD_MS
    return nav_symbols.SymbolStream(
        values=soft.astype(complex), uptime_ms=UPTIME_0_MS + period * np.arange(len(soft)),
        code_phase_ms=CODE_PHASE_0_MS + period * np.arange(len(soft)), symbol_period_ms=period,
        signal_type_id="GAL_E1", epochs_per_symbol=1, dropped_epochs=0, bit_sync=None,
        data_in_quadrature=False,
    )


def _word5(tow, wn=GST_WEEK):
    return inav.build_word(5, {
        "bgd_e1e5a": BGD_E1E5A_S, "bgd_e1e5b": BGD_E1E5B_S, "wn": wn, "tow": tow,
        "e1b_hs": 0, "e1b_dvs": 0,
    })


def _ephemeris_words(iod=77, svid=5, tow=1000):
    """Words 1 to 5 with one IOD_nav; word 5 first, so that it is the anchor."""
    return [
        _word5(tow),
        inav.build_word(1, {"iod_nav": iod, "t0e": 7200.0, "M0": 0.25, "e": 0.0002, "sqrt_a": 5440.6}),
        inav.build_word(2, {"iod_nav": iod, "Omega0": -0.4, "i0": 0.31, "omega": 0.2}),
        inav.build_word(3, {"iod_nav": iod, "Omega_dot": -5e-9 / np.pi, "Cuc": 1e-6, "Crs": 20.0}),
        inav.build_word(4, {"iod_nav": iod, "svid": svid, "t0c": 7200.0, "af0": 1e-5}),
    ]


def _page_uptime_ms(page_number, lead=LEAD):
    return UPTIME_0_MS + inav.SYMBOL_PERIOD_MS * (lead + inav.PAGE_SYMBOLS * page_number)


def _page_code_phase_ms(page_number, lead=LEAD):
    return CODE_PHASE_0_MS + inav.SYMBOL_PERIOD_MS * (lead + inav.PAGE_SYMBOLS * page_number)


# --- the channel decoder ------------------------------------------------------------

def test_a_good_channel_gives_an_anchor_in_gps_time_and_an_ephemeris():
    decoded = multi_signal.decode_inav_stream(_stream_of(_ephemeris_words(tow=1000)), "E05")
    assert decoded.failure is None, decoded.failure
    anchor = decoded.anchor
    assert anchor.sat_id == "E05"
    assert anchor.time_system == "GPST"
    assert anchor.tow_s == 1000
    assert anchor.week == GST_WEEK + 1024 == decoded.ephemeris.week
    assert anchor.source == "I/NAV word 5, TOW 1000"
    # Word 5 is the first page: its first sync symbol is symbol LEAD.
    assert decoded.anchor_uptime_ms == pytest.approx(_page_uptime_ms(0))
    assert anchor.code_phase_ms == pytest.approx(_page_code_phase_ms(0))
    eph = decoded.ephemeris
    assert isinstance(eph, GalEphemeris)
    assert eph.nav_message == "INAV"
    assert eph.sat_id == "E05" and eph.toe == 7200.0 and eph.toc == 7200.0
    assert eph.bgd_e1e5b == pytest.approx(BGD_E1E5B_S, abs=2.0**-32)


def test_the_anchor_is_the_first_word_with_both_wn_and_tow():
    """Word 6 has a TOW but no WN, so the anchor is the word 5 after it, not word 6."""
    words = [inav.build_word(6, {"tow": 998})] + _ephemeris_words(tow=1000)
    decoded = multi_signal.decode_inav_stream(_stream_of(words), "E05")
    assert decoded.failure is None, decoded.failure
    assert decoded.anchor.tow_s == 1000
    assert decoded.anchor_uptime_ms == pytest.approx(_page_uptime_ms(1))
    assert decoded.result.sow_is_consistent()


def test_a_valid_word_0_before_word_5_is_the_anchor():
    word0 = inav.build_word(0, {"time": inav.WORD0_TIME_VALID, "wn": GST_WEEK, "tow": 998})
    decoded = multi_signal.decode_inav_stream(_stream_of([word0] + _ephemeris_words(tow=1000)), "E05")
    assert decoded.anchor.tow_s == 998
    assert decoded.anchor.source.startswith("I/NAV word 0")
    assert decoded.anchor_uptime_ms == pytest.approx(_page_uptime_ms(0))


@pytest.mark.parametrize("sign", [1.0, -1.0])
def test_an_inverted_stream_gives_the_same_anchor(sign):
    decoded = multi_signal.decode_inav_stream(_stream_of(_ephemeris_words(), sign=sign), "E05")
    assert decoded.failure is None, decoded.failure
    assert decoded.result.inverted == (sign < 0)
    assert decoded.anchor.code_phase_ms == pytest.approx(_page_code_phase_ms(0))


def test_the_anchor_follows_the_decoders_tow_reference(monkeypatch):
    """
    The ICD ties the TOW to the first symbol of the page (offset 0).  The anchor reads
    the offset from `inav`, so a decoder that reports another reference moves it.
    """
    assert inav.TOW_REFERENCE_OFFSET_SYMBOLS == 0
    stream = _stream_of(_ephemeris_words())
    monkeypatch.setattr(inav, "TOW_REFERENCE_OFFSET_SYMBOLS", 3)
    decoded = multi_signal.decode_inav_stream(stream, "E05")
    assert decoded.anchor.code_phase_ms == pytest.approx(_page_code_phase_ms(0) + 3 * inav.SYMBOL_PERIOD_MS)
    assert decoded.anchor_uptime_ms == pytest.approx(_page_uptime_ms(0) + 3 * inav.SYMBOL_PERIOD_MS)


def test_anchor_from_inav_refuses_a_word_without_the_gst():
    stream = _stream_of(_ephemeris_words())
    result = inav.decode(stream.soft)
    with pytest.raises(ValueError, match="no WN and TOW"):
        obs.anchor_from_inav(stream, result.of_type(1)[0], "E05")
    late = replace(result.of_type(5)[0], symbol_index=len(stream.code_phase_ms))
    with pytest.raises(ValueError, match="past the end"):
        obs.anchor_from_inav(stream, late, "E05")


def test_a_set_without_word_4_is_a_failure_not_a_guess():
    decoded = multi_signal.decode_inav_stream(_stream_of(_ephemeris_words()[:4]), "E05")
    assert decoded.anchor is None and decoded.ephemeris is None
    assert "no set of words 1-4 with one IOD_nav" in decoded.failure


def test_noise_gives_no_page_and_no_anchor():
    stream = _stream_of([], lead=3000, seed=4)
    decoded = multi_signal.decode_inav_stream(stream, "E05")
    assert decoded.anchor is None
    assert "no page survived the CRC" in decoded.failure


def test_a_channel_with_no_symbols_is_reported(monkeypatch):
    empty = _stream_of([], lead=0)
    monkeypatch.setattr(multi_signal.nav_symbols, "extract", lambda outputs, signal_type_id: empty)
    decoded = multi_signal.decode_inav_channel("x", "E05")
    assert "never reached the state" in decoded.failure


def test_the_decoder_follows_the_signal_type(monkeypatch):
    stream = _stream_of(_ephemeris_words())
    asked = []

    def fake_extract(outputs, signal_type_id):
        asked.append(signal_type_id)
        return stream

    monkeypatch.setattr(multi_signal.nav_symbols, "extract", fake_extract)
    decoded = multi_signal.decode_beidou_channel("x", "E05", "GAL_E1")
    assert asked == ["GAL_E1"]
    assert decoded.anchor.tow_s == 1000
    assert multi_signal.E1_SIGNAL_TYPE_ID == "GAL_E1"


# --- group delay --------------------------------------------------------------------

def _decoded_ephemeris():
    return inav.assemble_ephemeris(inav.decode(_stream_of(_ephemeris_words()).soft), "E05")


def test_the_e1_group_delay_is_minus_bgd_e1e5b_unscaled():
    """ICD 5.1.5 Eq. 18: dt(E1) = dt(E1,E5b) - BGD(E1,E5b); the caller adds the term."""
    eph = _decoded_ephemeris()
    delay = obs.signal_group_delay_s(eph, "GAL_E1")
    assert delay == pytest.approx(-BGD_E1E5B_S, abs=2.0**-32)
    assert delay == eph.group_delay_e1_s()
    # Not the E5a term: that would scale BGD(E1,E5a) by about 1.79.
    assert abs(delay) < 2e-8


def test_the_group_delay_refuses_a_signal_that_the_clock_pair_does_not_serve():
    eph = _decoded_ephemeris()
    with pytest.raises(ValueError, match="F/NAV"):
        obs.signal_group_delay_s(eph, "GAL_E5A")  # an I/NAV clock is the (E1,E5b) clock
    with pytest.raises(ValueError, match="E5a only"):
        obs.signal_group_delay_s(eph, "GPS_L1CA")
    fnav_eph = replace(eph, nav_message="FNAV")
    with pytest.raises(ValueError, match="I/NAV"):
        obs.signal_group_delay_s(fnav_eph, "GAL_E1")


# --- a fix from decoded I/NAV ephemerides --------------------------------------------

def _words_for(eph, iod=9):
    return [
        inav.build_word(1, {"iod_nav": iod, "t0e": eph.toe, "M0": eph.M0, "e": eph.e, "sqrt_a": eph.sqrt_a}),
        inav.build_word(2, {"iod_nav": iod, "Omega0": eph.Omega0, "i0": eph.i0, "omega": eph.omega,
                            "i_dot": eph.i_dot}),
        inav.build_word(3, {"iod_nav": iod, "Omega_dot": eph.Omega_dot, "deln": eph.deln}),
        inav.build_word(4, {"iod_nav": iod, "svid": int(eph.sat_id[1:]), "t0c": eph.toc, "af0": eph.af0}),
        inav.build_word(5, {"bgd_e1e5b": BGD_E1E5B_S, "wn": 1233, "tow": int(TOE)}),
    ]


def test_a_fix_from_decoded_inav_ephemerides_recovers_the_receiver():
    """As the E5a fix of `test_nav_fnav.py`, with the E1 group delay applied."""
    truth = visible_constellation(6)
    decoded = {}
    for k, (_, eph) in enumerate(sorted(truth.items())):
        galileo_id = f"E{k + 1:02d}"
        renamed = type(eph)(**{**eph.__dict__, "sat_id": galileo_id})
        channel = multi_signal.decode_inav_stream(_stream_of(_words_for(renamed), seed=k), galileo_id)
        assert channel.failure is None, channel.failure
        decoded[galileo_id] = channel.ephemeris
    sat_ids = sorted(decoded)
    epochs = 3
    true_receive = TOE + np.arange(epochs) * 1.0
    transmit = np.zeros((epochs, len(sat_ids)))
    for i in range(epochs):
        for j, sat_id in enumerate(sat_ids):
            eph = decoded[sat_id]
            t_tx = _transit_solution(eph, true_receive[i], native_offset_s=0.0)
            transmit[i, j] = t_tx + eph.clock_correction_s(t_tx) + obs.signal_group_delay_s(eph, "GAL_E1")
    nominal_receive = true_receive + RECEIVER_BIAS_M / C
    observables = obs.Observables(
        epoch_uptime_ms=np.arange(epochs) * 1000.0, receive_time_s=nominal_receive, sat_ids=sat_ids,
        transmit_time_s=transmit, pseudorange_m=C * (nominal_receive[:, None] - transmit),
        week=2257, time_system="GPST", signal_type_ids={s: "GAL_E1" for s in sat_ids},
    )
    settings = nav.CorrectionSettings(
        satellite_clock=True, group_delay=True, sagnac=True, troposphere=False, ionosphere=False
    )
    series = nav.solve_series(
        observables, decoded, signal_type_id="GAL_E1", settings=settings,
        initial_position_ecef_m=REFERENCE_ECEF,
    )
    assert series.valid.all()
    assert np.linalg.norm(series.position_ecef_m - REFERENCE_ECEF, axis=1).max() < 1.0


# --- notebook 02 on a tracked synthetic E1 signal -------------------------------------

TRACK_LEAD_SYMBOLS = 250  # 1 s: the pull-in and the CS25 sync are done before the page
TRACK_TOW = 345_678
TRACK_BUFFERS = 32  # 3.2 s of 100 ms buffers: the lead, one 2 s page, and some spare


@pytest.fixture(scope="module")
def tracked_page():
    """
    A tracked E1 channel whose E1-B symbols are noise, one word-5 page, then noise.

    The generator repeats `nav_bits` from transmit time 0, one symbol per 4 ms, so the
    page's first symbol is sent at transmit time ``4 * TRACK_LEAD_SYMBOLS`` ms.  That is
    the truth for the anchor's code phase.  The loops are those of notebook 01 (code
    loop and subcarrier loop, as B1C), because a pseudorange test must use the receiver
    that makes the real pseudoranges.
    """
    rng = np.random.default_rng(11)
    total = TRACK_BUFFERS * 100 // gal_e1.DATA_SYMBOL_PERIOD_MS
    page = inav.soft_symbols(inav.encode_page(*inav.build_page(_word5(TRACK_TOW))))
    tail = total - TRACK_LEAD_SYMBOLS - len(page)
    bits = np.concatenate([
        np.where(rng.integers(0, 2, TRACK_LEAD_SYMBOLS) == 1, -1.0, 1.0),
        page,
        np.where(rng.integers(0, 2, tail) == 1, -1.0, 1.0),
    ])
    return _acquire_and_track(
        noise_sigma=1.0, buffers=TRACK_BUFFERS, nav_bits=bits,
        loop_params=_double_estimator_loop_params(),
    )


def test_notebook_02_steps_give_the_true_transmit_time(tracked_page, monkeypatch):
    """
    Section 4 (decode and anchor) and section 6 (observables) of notebook 02 on a tracked
    channel.  One page cannot make an ephemeris, so the ephemeris step is replaced; the
    timing is what this test checks.
    """
    monkeypatch.setattr(multi_signal.inav, "assemble_ephemeris", lambda result, sat_id: "ephemeris")
    outputs = tracked_page.outputs
    decoded = multi_signal.decode_beidou_channel(outputs, SIGNAL_ID, "GAL_E1")
    assert decoded.failure is None, decoded.failure
    assert decoded.result.word_types == [5]
    assert not decoded.result.inverted  # the E1-C replica carries the ICD sign (D-125)
    anchor = decoded.anchor
    assert anchor.tow_s == TRACK_TOW
    assert anchor.week == GST_WEEK + 1024

    page_start_ms = TRACK_LEAD_SYMBOLS * gal_e1.DATA_SYMBOL_PERIOD_MS
    assert abs(anchor.code_phase_ms - page_start_ms) * CHIPS_PER_MS < 0.05
    rate = 1.0 + SEED_DOPPLER_HZ / gal_e1.CARRIER_FREQ_HZ
    true_uptime_ms = (page_start_ms - SEED_CODE_PHASE_MS) / rate
    assert decoded.anchor_uptime_ms == pytest.approx(true_uptime_ms, abs=gal_e1.DATA_SYMBOL_PERIOD_MS)

    observations = obs.form_observables(
        {SIGNAL_ID: outputs}, {SIGNAL_ID: anchor}, epoch_interval_ms=100.0, week=anchor.week,
        code_rate_chips_per_sec=gal_e1.CODE_RATE_CHIPS_PER_SEC,
    )
    transmit = observations.transmit_time_s[:, 0]
    valid = np.isfinite(transmit)
    assert valid.sum() > 10
    truth_code_phase_ms = SEED_CODE_PHASE_MS + observations.epoch_uptime_ms[valid] * rate
    truth_transmit = TRACK_TOW + (truth_code_phase_ms - page_start_ms) * 1e-3
    # 10 ns is 3 m, 0.01 chip.  The subcarrier correction is part of the code phase here.
    assert np.abs(transmit[valid] - truth_transmit).max() < 10e-9
