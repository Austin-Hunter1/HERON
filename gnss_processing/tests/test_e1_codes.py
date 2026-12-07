"""
Tests for the Galileo E1 spreading codes (`utils.gal_e1`, Phase P1 of `docs/GAL_E1_PORT_PLAN.md`).

Three lines of defence:

* ICD values typed into this file: the first 44 hex symbols of the E1-B and E1-C codes of PRN 1
  (from the ICD attachments C7_E1B.txt and C8_E1C.txt) and the CS25_1 binary that the ICD prints;
* the check script `docs/icd/verify_e1_tables.py`, which compared the JSON with the ICD PDF
  chip by chip.  Its hex conversion shares no code with `gal_e1`, so agreement over every chip
  checks the conversion and the chip mapping;
* code statistics, the CBOC constants and error handling.
"""

from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path

import numpy as np
import pytest

from utils import gal_e1

ICD_DIR = Path(__file__).parent.parent / "docs" / "icd"
ALL_PRNS = range(1, 51)
CODE_LENGTH = 4092

# First 44 hex symbols of code number 1, copied from the ICD Issue 2.2 PDF attachments.
E1B_PRN1_START_HEX = "F5D710130573541B9DBD4FD9E9B20A0D59D144C54BC7"
E1C_PRN1_START_HEX = "B39340CA1C817D81EF4FAE4E95BF3504A7709089FB48"


@pytest.fixture(scope="module")
def tables() -> dict:
    return json.loads((ICD_DIR / "e1_code_tables.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def reference():
    spec = importlib.util.spec_from_file_location("verify_e1_tables", ICD_DIR / "verify_e1_tables.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _hex_of_chips(signs: np.ndarray) -> str:
    """Map +1/-1 chips back to ICD hex (-1 is logic 1), first chip as the MSB."""
    bits = "".join("1" if s < 0 else "0" for s in signs)
    return "".join(format(int(bits[i : i + 4], 2), "X") for i in range(0, len(bits), 4))


# --------------------------------------------------------------------------
# The ICD values
# --------------------------------------------------------------------------

def test_the_prn1_codes_start_with_the_icd_symbols():
    assert _hex_of_chips(gal_e1.generate_data_code(1)[:176]) == E1B_PRN1_START_HEX
    assert _hex_of_chips(gal_e1.generate_pilot_code(1)[:176]) == E1C_PRN1_START_HEX


@pytest.mark.parametrize(
    "component, generate", [("E1B", gal_e1.generate_data_code), ("E1C", gal_e1.generate_pilot_code)]
)
def test_every_chip_of_every_code_equals_the_table(tables, reference, component, generate):
    for prn in ALL_PRNS:
        bits = reference.hex_to_bits(tables["primary_hex"][component][str(prn)], CODE_LENGTH)
        expected = 1 - 2 * np.array([int(b) for b in bits], dtype=np.int8)
        assert np.array_equal(generate(prn), expected), (component, prn)


def test_the_cs25_secondary_code_is_the_icd_binary(reference):
    code = gal_e1.pilot_secondary_code()
    assert len(code) == 25
    assert "".join("1" if c < 0 else "0" for c in code) == reference.CS25_BINARY_FROM_ICD


# --------------------------------------------------------------------------
# Shape and statistics
# --------------------------------------------------------------------------

@pytest.mark.parametrize("generate", [gal_e1.generate_data_code, gal_e1.generate_pilot_code])
def test_codes_have_the_right_shape_and_values(generate):
    for prn in ALL_PRNS:
        chips = generate(prn)
        assert chips.dtype == np.int8 and len(chips) == CODE_LENGTH
        assert set(np.unique(chips)) == {-1, 1}


def test_codes_are_read_only_so_a_caller_cannot_change_the_cache():
    with pytest.raises(ValueError):
        gal_e1.generate_data_code(1)[0] = 0
    with pytest.raises(ValueError):
        gal_e1.pilot_secondary_code()[0] = 0


@pytest.mark.parametrize("generate", [gal_e1.generate_data_code, gal_e1.generate_pilot_code])
def test_codes_have_low_correlation(generate):
    """Memory codes are optimised for this; a wrong table row would show a high side lobe."""
    spectra = [np.fft.fft(generate(p).astype(float)) for p in ALL_PRNS]
    for spectrum in spectra[:10]:
        auto = np.abs(np.fft.ifft(spectrum * np.conj(spectrum)))
        assert auto[0] == pytest.approx(float(CODE_LENGTH))
        assert auto[1:].max() < 0.1 * CODE_LENGTH
    for i in range(0, 50, 7):
        for j in range(i + 1, 50, 9):
            assert np.abs(np.fft.ifft(spectra[i] * np.conj(spectra[j]))).max() < 0.1 * CODE_LENGTH


def test_the_data_and_pilot_codes_differ_for_every_prn():
    for prn in ALL_PRNS:
        a = gal_e1.generate_data_code(prn).astype(float)
        b = gal_e1.generate_pilot_code(prn).astype(float)
        assert abs(a @ b) < 0.1 * CODE_LENGTH


# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

def test_the_constants_follow_the_icd():
    assert gal_e1.CARRIER_FREQ_HZ == 1575.42e6
    # 4092 chips at 1.023 Mcps is the 4 ms primary period.
    assert gal_e1.PRIMARY_CODE_LENGTH / gal_e1.CODE_RATE_CHIPS_PER_SEC * 1e3 == pytest.approx(4.0)
    assert gal_e1.PRIMARY_PERIOD_MS == 4
    # One I/NAV symbol (250 sps) is exactly one primary period.
    assert gal_e1.DATA_SYMBOL_PERIOD_MS == 1000 // gal_e1.DATA_SYMBOL_RATE_SPS == gal_e1.PRIMARY_PERIOD_MS
    # The CS25 tiered code lasts 100 ms.
    assert gal_e1.PILOT_SECONDARY_LENGTH * gal_e1.PRIMARY_PERIOD_MS == 100


def test_the_cboc_constants_follow_the_icd():
    # The two weights hold all the power, the BOC(6,1) part 1/11 of it.
    assert gal_e1.CBOC_ALPHA**2 + gal_e1.CBOC_BETA**2 == pytest.approx(1.0)
    assert gal_e1.CBOC_BETA**2 == pytest.approx(1.0 / 11.0)
    # Whole sub-chips per chip, which the correlator needs: 2 for BOC(1,1), 12 for BOC(6,1).
    for rate, sub_chips in ((gal_e1.BOC11_SUBCARRIER_RATE_HZ, 2), (gal_e1.BOC61_SUBCARRIER_RATE_HZ, 12)):
        assert 2 * rate / gal_e1.CODE_RATE_CHIPS_PER_SEC == pytest.approx(sub_chips)
    assert (gal_e1.E1B_BOC61_SIGN, gal_e1.E1C_BOC61_SIGN, gal_e1.E1C_COMPOSITE_SIGN) == (1, -1, -1)
    assert math.isclose(gal_e1.CBOC_ALPHA, math.sqrt(10 / 11))


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------

@pytest.mark.parametrize("prn", [0, 51, -3])
def test_a_prn_outside_1_to_50_is_refused(prn):
    for generate in (gal_e1.generate_data_code, gal_e1.generate_pilot_code):
        with pytest.raises(ValueError, match="PRN"):
            generate(prn)


def test_a_missing_table_file_gives_a_clear_error(tmp_path, monkeypatch):
    gal_e1.load_code_tables.cache_clear()
    monkeypatch.setattr(gal_e1, "CODE_TABLES_PATH", tmp_path / "absent.json")
    try:
        with pytest.raises(RuntimeError, match="cannot read"):
            gal_e1.load_code_tables()
    finally:
        gal_e1.load_code_tables.cache_clear()


def test_a_short_code_in_the_table_gives_a_clear_error(tables, tmp_path, monkeypatch):
    broken = json.loads(json.dumps(tables))
    broken["primary_hex"]["E1C"]["7"] = broken["primary_hex"]["E1C"]["7"][:-1]
    path = tmp_path / "e1_code_tables.json"
    path.write_text(json.dumps(broken), encoding="utf-8")
    gal_e1.load_code_tables.cache_clear()
    monkeypatch.setattr(gal_e1, "CODE_TABLES_PATH", path)
    try:
        with pytest.raises(RuntimeError, match="hex symbols"):
            gal_e1.load_code_tables()
    finally:
        gal_e1.load_code_tables.cache_clear()
