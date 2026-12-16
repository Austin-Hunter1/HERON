"""
Galileo I/NAV decoding on E1-B (Phase P4 of `docs/GAL_E1_PORT_PLAN.md`).

The tests check the channel coding against the ICD's own examples (Annex D.2 and the
encoded SSP of Table 85), the word layouts by a round trip, the stream decoder (sync,
both polarities, CRC), the ephemeris assembly from words 1 to 5, the TOW reference, and
one end-to-end run: encoded symbols -> E1 signal -> `GalE1` tracking -> `symbols.extract`
-> `inav.decode`.
"""

from __future__ import annotations

from itertools import pairwise

import numpy as np
import pytest

from utils.nav import fnav, inav
from utils.nav import primitives as prim
from utils.nav.ephemeris import GalEphemeris

# --- ICD Annex D.2 (Issue 2.2, page 96): the I/NAV coding example ---------------------
# Copied from the ICD text; the spaces of the ICD print are removed.

ANNEX_D2_INPUT_120 = (
    "11111111" "11110000" "11001100" "10101010" "00000000" "00001111" "00110011" "01010101"
    "11100011" "11101100" "11011111" "10001010" "00011100" "00010011" "01000000"
)
ANNEX_D2_ENCODED_240 = (
    "10001100" "00011010" "10101010" "01110011" "00110001" "01011010" "01101111" "01011001"
    "01111000" "10010101" "01010101" "10001100" "11001110" "10100101" "10010000" "10100110"
    "10000100" "00000010" "00000010" "00011011" "10011001" "11101011" "01011100" "00011000"
    "10111011" "11111101" "11111101" "11100100" "01010011" "00100010"
)
ANNEX_D2_INTERLEAVED_240 = (
    "10100000" "01011111" "10001100" "11110000" "01011110" "10100000" "00011001" "11100011"
    "10101000" "01010000" "01001111" "01010111" "01111000" "10000110" "11111010" "11100111"
    "10011000" "00011111" "11100010" "00001001" "11110110" "00001001" "11000111" "01100000"
    "10010111" "01001000" "11000110" "11011001" "00000111" "00111010"
)

# ICD Table 85: the last 16 coded symbols of an E1 page part for each SSP.
ENCODED_SSP = {1: "1110100100100101", 2: "0110110001001110", 3: "1101000000111110"}


def _bits(text: str) -> np.ndarray:
    return np.array([int(c) for c in text], dtype=np.uint8)


def _text(bits: np.ndarray) -> str:
    return "".join(str(int(b)) for b in bits)


# --- channel coding: the ICD's own examples ------------------------------------------

def test_the_annex_d2_strings_have_the_icd_lengths():
    assert len(ANNEX_D2_INPUT_120) == inav.PART_BITS
    assert len(ANNEX_D2_ENCODED_240) == inav.CODED_SYMBOLS
    assert len(ANNEX_D2_INTERLEAVED_240) == inav.CODED_SYMBOLS
    assert ANNEX_D2_INPUT_120.endswith("000000")  # the tail bits


def test_encoder_reproduces_the_annex_d2_example():
    coded = inav.convolutional_encode(_bits(ANNEX_D2_INPUT_120))
    assert _text(coded) == ANNEX_D2_ENCODED_240
    assert _text(inav.interleave(coded)) == ANNEX_D2_INTERLEAVED_240
    symbols = inav.encode_part(_bits(ANNEX_D2_INPUT_120))
    assert _text(symbols[:10]) == inav.SYNC_PATTERN == "0101100000"
    assert _text(symbols[10:]) == ANNEX_D2_INTERLEAVED_240


def test_decoder_inverts_the_annex_d2_example():
    coded = inav.soft_symbols(_bits(ANNEX_D2_INTERLEAVED_240))
    assert _text(inav.decode_coded_symbols(coded)) == ANNEX_D2_INPUT_120


def test_deinterleave_inverts_interleave():
    x = np.arange(inav.CODED_SYMBOLS)
    assert np.array_equal(inav.deinterleave(inav.interleave(x)), x)
    with pytest.raises(ValueError, match="240"):
        inav.interleave(np.zeros(239))


def test_viterbi_corrects_errors_in_the_symbols():
    coded = inav.soft_symbols(_bits(ANNEX_D2_INTERLEAVED_240))
    coded[np.random.default_rng(3).choice(240, 6, replace=False)] *= -1.0
    assert _text(inav.decode_coded_symbols(coded)) == ANNEX_D2_INPUT_120


@pytest.mark.parametrize("ssp", [1, 2, 3])
def test_the_encoded_ssp_agrees_with_icd_table_85(ssp):
    """The last 16 coded symbols of an odd part (SSP + tail) must be the ICD sequence."""
    _even, odd = inav.build_page(inav.build_word(5), ssp=ssp)
    coded = inav.convolutional_encode(odd)
    assert _text(coded[-16:]) == ENCODED_SSP[ssp]


# --- word fields ---------------------------------------------------------------------

def test_the_layout_tables_have_no_overlap_and_end_inside_the_word():
    for word_type, table in inav.FIELDS.items():
        spans = sorted((start, start + width - 1, name) for name, (start, width, *_r) in table.items())
        assert spans[0][0] > 6, word_type  # after the word type
        for (_, end, name), (start, _, nxt) in pairwise(spans):
            assert end < start, (word_type, name, nxt)
        assert spans[-1][1] <= inav.WORD_BITS


def test_the_ephemeris_widths_add_up_as_the_icd_tables_say():
    """Tables 42 to 46: the named fields plus the reserved or spare bits fill 128 bits."""
    spare = {1: 2, 2: 2, 3: 0, 4: 2, 5: 23, 6: 3}
    for word_type, spare_bits in spare.items():
        used = sum(width for (_s, width, *_r) in inav.FIELDS[word_type].values())
        assert 6 + used + spare_bits == inav.WORD_BITS, word_type


WORD_VALUES = {
    0: {"time": 2, "wn": 1300, "tow": 345601},
    1: {"iod_nav": 517, "t0e": 36000.0, "M0": -0.71, "e": 0.00031, "sqrt_a": 5440.61},
    2: {"iod_nav": 517, "Omega0": 0.42, "i0": 0.31, "omega": -0.9, "i_dot": -1.2e-11},
    3: {"iod_nav": 517, "Omega_dot": -1.8e-9, "deln": 1.0e-9, "Cuc": -1e-6, "Cus": 7e-6,
        "Crc": 210.5, "Crs": -12.25, "sisa_e1e5b": 107},
    4: {"iod_nav": 517, "svid": 11, "Cic": 2e-8, "Cis": -4e-8, "t0c": 36000.0,
        "af0": -2.1e-4, "af1": 3.0e-12, "af2": 0.0},
    5: {"ai0": 62.25, "ai1": 0.2, "ai2": 0.003, "iono_flags": 0, "bgd_e1e5a": 4.0e-9,
        "bgd_e1e5b": 4.6e-9, "e5b_hs": 0, "e1b_hs": 0, "e5b_dvs": 0, "e1b_dvs": 0,
        "wn": 1300, "tow": 345625},
    6: {"a0_utc": 1e-9, "a1_utc": 1e-15, "dt_ls": 18, "t0t": 86400.0, "wn0t": 20,
        "wn_lsf": 137, "dn": 7, "dt_lsf": 18, "tow": 345627},
    10: {"iod_a": 3, "a0g": 3e-9, "a1g": 0.0, "t0g": 3600.0, "wn0g": 20},
}


@pytest.mark.parametrize("word_type", sorted(WORD_VALUES))
def test_word_fields_round_trip(word_type):
    values = WORD_VALUES[word_type]
    parsed = inav.parse_word(inav.build_word(word_type, values))
    for name, value in values.items():
        scale = inav.FIELDS[word_type][name][3]
        assert parsed[name] == pytest.approx(value, abs=scale), name


@pytest.mark.parametrize("word_type", sorted(WORD_VALUES))
def test_each_word_type_round_trips_through_the_channel(word_type):
    even, odd = inav.build_page(inav.build_word(word_type, WORD_VALUES[word_type]))
    result = inav.decode(inav.soft_symbols(inav.encode_page(even, odd)))
    assert [p.word_type for p in result.pages] == [word_type]
    assert result.pages[0].fields == inav.parse_word(inav.build_word(word_type, WORD_VALUES[word_type]))


def test_word_0_time_is_kept_only_when_the_time_field_is_10():
    valid = inav.parse_word(inav.build_word(0, {"time": 2, "wn": 1300, "tow": 100}))
    assert valid["wn"] == 1300 and valid["tow"] == 100
    spare = inav.parse_word(inav.build_word(0, {"time": 0, "wn": 1300, "tow": 100}))
    assert "tow" not in spare and "wn" not in spare


def test_a_field_that_does_not_fit_is_refused():
    with pytest.raises(ValueError, match="does not fit"):
        inav.build_word(4, {"svid": 100})


def test_the_crc_covers_both_parts_and_not_the_ssp():
    """ICD Table 38: the CRC covers 114 even bits and 82 odd bits; SSP and tail are outside."""
    even, odd = inav.build_page(inav.build_word(5, WORD_VALUES[5]))
    covered = np.concatenate([even[:114], odd[:82]])
    assert len(covered) == 196
    assert prim.crc24q_check(np.concatenate([covered, odd[82:106]]))
    assert np.all(even[114:] == 0) and np.all(odd[114:] == 0)  # tail bits


# --- the stream decoder --------------------------------------------------------------

def _page_symbols(word_type, values, ssp=1):
    even, odd = inav.build_page(inav.build_word(word_type, values), ssp=ssp)
    return inav.soft_symbols(inav.encode_page(even, odd))


def _subframe_words(iod=77, tow=1001, wn=1300):
    """Words 2, 4, 1, 3, 5 as E1-B sends them (Table 40 order, one per 2 s page)."""
    return [
        (2, {"iod_nav": iod, "Omega0": -0.4, "i0": 0.31, "omega": 0.2, "i_dot": 1e-11}),
        (4, {"iod_nav": iod, "svid": 5, "Cic": 2e-7, "Cis": -1e-7, "t0c": 7200.0, "af0": 1e-5,
             "af1": -2e-12}),
        (1, {"iod_nav": iod, "t0e": 7200.0, "M0": 0.25, "e": 0.0002, "sqrt_a": 5440.6}),
        (3, {"iod_nav": iod, "Omega_dot": -5e-9 / np.pi, "Cuc": 1e-6, "Crs": 20.0,
             "sisa_e1e5b": 107}),
        (5, {"bgd_e1e5a": 3e-9, "bgd_e1e5b": 4e-9, "e1b_hs": 0, "e1b_dvs": 0, "wn": wn,
             "tow": tow + 8}),
    ]


def _stream(words, lead=137, sign=1.0, noise=0.0, seed=0):
    rng = np.random.default_rng(seed)
    soft = np.concatenate([rng.normal(0, 1, lead)] + [_page_symbols(t, v) for t, v in words])
    return sign * (soft + noise * rng.normal(0, 1, len(soft)))


@pytest.mark.parametrize("sign", [1.0, -1.0])
def test_pages_are_found_in_either_polarity(sign):
    result = inav.decode(_stream(_subframe_words(), sign=sign))
    assert [p.word_type for p in result.pages] == [2, 4, 1, 3, 5]
    assert [p.symbol_index for p in result.pages] == [137 + 500 * k for k in range(5)]
    assert result.inverted == (sign < 0)
    assert all(p.inverted == (sign < 0) for p in result.pages)
    assert result.synced and result.frames is result.pages
    assert result.word_types == [1, 2, 3, 4, 5]


def test_pages_survive_noise():
    result = inav.decode(_stream(_subframe_words(), noise=0.5, seed=5))
    assert [p.word_type for p in result.pages] == [2, 4, 1, 3, 5]


def test_noise_gives_no_page_and_no_guess():
    noise = np.random.default_rng(4).normal(0, 1, 6000)
    result = inav.decode(noise)
    assert result.pages == [] and not result.synced


def test_a_wrong_crc_is_rejected():
    even, odd = inav.build_page(inav.build_word(5, WORD_VALUES[5]))
    odd = odd.copy()
    odd[90] ^= 1  # one CRC bit
    assert inav.decode(inav.soft_symbols(inav.encode_page(even, odd))).pages == []
    even2, odd2 = inav.build_page(inav.build_word(5, WORD_VALUES[5]))
    even2 = even2.copy()
    even2[50] ^= 1  # one data bit of the even part
    assert inav.decode(inav.soft_symbols(inav.encode_page(even2, odd2))).pages == []


def test_parts_in_the_wrong_order_are_rejected():
    even, odd = inav.build_page(inav.build_word(5, WORD_VALUES[5]))
    swapped = np.concatenate([inav.encode_part(odd), inav.encode_part(even)])
    assert inav.decode(inav.soft_symbols(swapped)).pages == []


def test_an_alert_page_is_not_kept():
    """Alert pages have a horizontal CRC over E5b-I and E1-B; E1 alone cannot check it."""
    even, odd = inav.build_page(inav.build_word(5, WORD_VALUES[5]))
    even, odd = even.copy(), odd.copy()
    even[1] = odd[1] = inav.ALERT_PAGE_TYPE
    covered = np.concatenate([even[:114], odd[:82]])
    odd[82:106] = prim.bits_from_int(prim.crc24q(covered), 24)
    assert inav.decode(inav.soft_symbols(inav.encode_page(even, odd))).pages == []


def test_a_corrupted_page_is_dropped_and_the_others_survive():
    soft = _stream(_subframe_words())
    start = 137 + 500  # page 2 (word 4): wreck its coded symbols
    soft[start + 20 : start + 400] = np.random.default_rng(9).normal(0, 1, 380)
    assert [p.word_type for p in inav.decode(soft).pages] == [2, 1, 3, 5]


def test_the_ssp_is_read():
    words = _subframe_words()
    soft = np.concatenate([_page_symbols(t, v, ssp=1 + k % 3) for k, (t, v) in enumerate(words)])
    assert [p.ssp for p in inav.decode(soft).pages] == [1, 2, 3, 1, 2]


# --- time ----------------------------------------------------------------------------

def test_the_tow_refers_to_the_first_symbol_of_the_even_part():
    assert inav.TOW_REFERENCE_OFFSET_SYMBOLS == 0
    assert inav.SYMBOL_PERIOD_MS == 4 and inav.PAGE_SYMBOLS == 500
    assert inav.GST_WEEK_TO_GPS_WEEK == fnav.GST_WEEK_TO_GPS_WEEK == 1024


def test_time_of_week_consistency_follows_the_symbol_spacing():
    # Word 5 at page 4 (8 s after page 0) and word 6 at page 6: 4 s apart.
    good = _subframe_words(tow=1001) + [(4, _subframe_words()[1][1]),
                                        (6, {"tow": 1001 + 12})]
    result = inav.decode(_stream(good))
    assert [p.word_type for p in result.gst_pages()] == [5, 6]
    assert result.sow_is_consistent()
    wrong = _subframe_words(tow=1001) + [(4, _subframe_words()[1][1]), (6, {"tow": 1001 + 13})]
    assert not inav.decode(_stream(wrong)).sow_is_consistent()


# --- the ephemeris -------------------------------------------------------------------

def test_a_full_subframe_assembles_an_ephemeris():
    result = inav.decode(_stream(_subframe_words(iod=77, wn=1300)))
    eph = inav.assemble_ephemeris(result, "E05")
    assert isinstance(eph, GalEphemeris)
    assert eph.nav_message == "INAV"
    assert eph.sat_id == "E05" and eph.week == 1300 + 1024 and eph.iode == 77
    assert eph.toe == 7200.0 and eph.toc == 7200.0
    assert eph.sqrt_a == pytest.approx(5440.6, abs=2.0**-19)
    assert eph.e == pytest.approx(0.0002, abs=2.0**-33)
    assert eph.M0 == pytest.approx(0.25, abs=2.0**-31)
    assert eph.i0 == pytest.approx(0.31, abs=2.0**-31)
    assert eph.Omega_dot == pytest.approx(-5e-9 / np.pi, abs=2.0**-43)
    assert eph.Cic == pytest.approx(2e-7, abs=2.0**-29)
    assert eph.af0 == pytest.approx(1e-5, abs=2.0**-34)
    assert eph.af1 == pytest.approx(-2e-12, abs=2.0**-46)
    assert eph.bgd_e1e5a == pytest.approx(3e-9, abs=2.0**-32)
    assert eph.bgd_e1e5b == pytest.approx(4e-9, abs=2.0**-32)
    assert eph.health == 0 and eph.data_valid


def test_an_ephemeris_needs_words_1_to_4_with_one_iod_and_word_5():
    words = _subframe_words()
    assert inav.assemble_ephemeris(inav.decode(_stream(words[:4])), "E05") is None  # no word 5
    no_word_3 = [w for w in words if w[0] != 3]
    assert inav.assemble_ephemeris(inav.decode(_stream(no_word_3)), "E05") is None
    mixed = [w for w in words if w[0] != 3] + [w for w in _subframe_words(iod=78) if w[0] == 3]
    assert inav.assemble_ephemeris(inav.decode(_stream(mixed)), "E05") is None


def test_health_and_data_validity_come_from_the_e1b_flags():
    words = _subframe_words()
    words[4] = (5, {**words[4][1], "e1b_hs": 2, "e1b_dvs": 1, "e5b_hs": 0})
    eph = inav.assemble_ephemeris(inav.decode(_stream(words)), "E05")
    assert eph.health == 2 and not eph.data_valid


def test_the_e1_group_delay_is_minus_bgd_e1e5b():
    """ICD 5.1.5 Eq. 18: dt_SV(E1) = dt_SV(E1,E5b) - BGD(E1,E5b)."""
    eph = inav.assemble_ephemeris(inav.decode(_stream(_subframe_words())), "E05")
    assert eph.group_delay_e1_s() == pytest.approx(-4e-9, abs=2.0**-32)
    with pytest.raises(ValueError, match="F/NAV"):
        eph.group_delay_s()  # the E5a term is not defined for the (E1,E5b) clock


def test_an_fnav_ephemeris_refuses_the_e1_group_delay_and_keeps_its_e5a_term():
    pages = [fnav.build_page(1, {"svid": 5, "iod_nav": 3, "bgd_e1e5a": 3e-9, "wn": 1250}),
             fnav.build_page(2, {"iod_nav": 3, "sqrt_a": 5440.6}),
             fnav.build_page(3, {"iod_nav": 3}), fnav.build_page(4, {"iod_nav": 3})]
    soft = np.concatenate([fnav.soft_symbols(fnav.encode_page(p)) for p in pages])
    eph = fnav.assemble_ephemeris(fnav.decode(soft), "E05")
    assert eph.nav_message == "FNAV" and eph.bgd_e1e5b == 0.0
    assert eph.group_delay_s() == pytest.approx(-1.7933 * 3e-9, rel=1e-3, abs=2.0**-31)
    with pytest.raises(ValueError, match="I/NAV"):
        eph.group_delay_e1_s()


# --- end to end: encoded symbols -> E1 signal -> GalE1 tracking -> decode -------------

def test_a_tracked_e1_signal_decodes():
    """
    One page (word 5) repeats on E1-B.  The channel tracks it from synthetic samples,
    `symbols.extract` gives the soft symbols, and `inav.decode` finds the word with the
    true symbol alignment.  The generator keys symbol k to code period k, and the page
    is rotated so that its even part starts at symbol 200 + 500 n.  The stream starts
    near symbol 100 (after the CS25 sync), so one whole page fits in the 3.2 s run.
    """
    from utils.gal_e1 import DATA_SYMBOL_PERIOD_MS
    from utils.nav import symbols

    from .test_e1 import _acquire_and_track

    page_start = 200
    page = np.roll(_page_symbols(5, WORD_VALUES[5]), page_start)
    adapter = _acquire_and_track(noise_sigma=1.0, buffers=32, nav_bits=page)
    stream = symbols.extract(adapter.outputs, "GAL_E1")
    result = inav.decode(stream.soft)
    assert result.synced, "no page decoded from the tracked signal"
    assert {p.word_type for p in result.pages} == {5}
    assert not result.inverted
    for p in result.pages:
        first_symbol = round(stream.code_phase_ms[p.symbol_index] / DATA_SYMBOL_PERIOD_MS)
        assert first_symbol % inav.PAGE_SYMBOLS == page_start
        assert p.fields["tow"] == WORD_VALUES[5]["tow"]
