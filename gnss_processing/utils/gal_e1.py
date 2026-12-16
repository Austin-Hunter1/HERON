"""
Galileo E1 spreading codes and signal constants (Galileo OS SIS ICD Issue 2.2).

E1 is on 1575.42 MHz with GPS L1 C/A, GPS L1C and BeiDou B1C.  It has two components with equal
power on the same carrier phase:

* E1-B -- the data component.  It carries I/NAV at 250 symbols/s, so one symbol lasts 4 ms,
  exactly one primary-code period.  It has no secondary code.
* E1-C -- the dataless pilot.  It has the 25-chip secondary code CS25_1 (the same for every
  satellite).  One secondary chip lasts one 4 ms primary period, so the tiered code lasts 100 ms.

Each primary code has 4092 chips at 1.023 Mcps.  These are memory codes: no generator makes
them, so all 100 are data in `docs/icd/e1_code_tables.json`.  `docs/icd/verify_e1_tables.py`
copied them from the ICD's PDF attachments and checks them chip by chip (D-125).

The modulation is CBOC: a weighted sum of a BOC(1,1) and a BOC(6,1) sine-phased subcarrier,
CBOC(+) on E1-B and CBOC(-) on E1-C (ICD Eq. 11 and 12, Table 10).  This module only gives the numbers.
`utils.signal_interfaces.GalE1` attaches the subcarriers to the codes (Phase P2 of
`docs/GAL_E1_PORT_PLAN.md`).

The port follows Frances Bailey's Gal-E1 module (github.com/francesgbailey/Gal-E1) and the
pattern of `utils.gal_e5a`.  Every code is a read-only ``int8`` array of +1 and -1.  Logic 0 is
+1 and logic 1 is -1, the same as ``1 - 2 * bits``.  (c) European Union 2025: keep this notice
with copies of the tables.
"""

from __future__ import annotations

import json
import math
from functools import cache, lru_cache
from pathlib import Path

import numpy as np

# --- Signal constants (ICD Tables 10 and 11) ---------------------------------
CARRIER_FREQ_HZ = 1575.42e6
CODE_RATE_CHIPS_PER_SEC = 1.023e6
PRIMARY_CODE_LENGTH = 4092
PRIMARY_PERIOD_MS = 4
DATA_SYMBOL_RATE_SPS = 250
DATA_SYMBOL_PERIOD_MS = 4
PILOT_SECONDARY_LENGTH = 25

# --- CBOC constants (ICD Eq. 12, Table 10) ----------------------------------
# s_E1(t) = (1/sqrt 2) * [ e_B(t) (alpha sc_a(t) + beta sc_b(t))
#                         - e_C(t) (alpha sc_a(t) - beta sc_b(t)) ],
# sc_X(t) = sgn(sin(2 pi R_s,X t)): sine phase.  sc_a is BOC(1,1) (1.023 MHz) and sc_b is
# BOC(6,1) (6.138 MHz).  The BOC(6,1) parts hold 1/11 of the power.
BOC11_SUBCARRIER_RATE_HZ = 1.023e6
BOC61_SUBCARRIER_RATE_HZ = 6.138e6
CBOC_ALPHA = math.sqrt(10.0 / 11.0)
CBOC_BETA = math.sqrt(1.0 / 11.0)
# Sign of the BOC(6,1) term: CBOC(+) ("in-phase") on E1-B, CBOC(-) ("anti-phase") on E1-C.
E1B_BOC61_SIGN = 1
E1C_BOC61_SIGN = -1
# E1-C enters the composite signal with a minus sign (Eq. 12).  A receiver that tracks the
# carrier on E1-C sees E1-B data symbols with the opposite sign; Phase P2 must allow for it.
E1C_COMPOSITE_SIGN = -1

# --- Code numbers (ICD 3.6) --------------------------------------------------
FIRST_PRN = 1
LAST_PRN = 50  # codes exist for 50; SVID 1 to 36 are assigned
LAST_ASSIGNED_PRN = 36

_COMPONENTS = ("E1B", "E1C")

CODE_TABLES_PATH = (
    Path(__file__).resolve().parent.parent / "docs" / "icd" / "e1_code_tables.json"
)


@lru_cache(maxsize=1)
def load_code_tables() -> dict:
    """
    Read the ICD code tables once, and check that every code is there and has the right length.

    A missing or broken file stops with a clear message, because a wrong code matches no
    satellite and the failure would otherwise show only as a failed acquisition.
    """
    try:
        with CODE_TABLES_PATH.open(encoding="utf-8") as handle:
            tables = json.load(handle)
    except (OSError, ValueError) as error:
        raise RuntimeError(f"cannot read the E1 code tables {CODE_TABLES_PATH}: {error}") from error
    hex_symbols = PRIMARY_CODE_LENGTH // 4
    for component in _COMPONENTS:
        codes = tables.get("primary_hex", {}).get(component, {})
        missing = [n for n in range(FIRST_PRN, LAST_PRN + 1) if str(n) not in codes]
        if missing:
            raise RuntimeError(f"{component} table in {CODE_TABLES_PATH} lacks code {missing}")
        short = [n for n, text in codes.items() if len(text) != hex_symbols]
        if short:
            raise RuntimeError(
                f"{component} codes {short} in {CODE_TABLES_PATH} do not have {hex_symbols} hex symbols"
            )
    if "CS25_1_hex" not in tables.get("secondary", {}):
        raise RuntimeError(f"the CS25_1 secondary code is missing from {CODE_TABLES_PATH}")
    return tables


def _check_prn(prn: int) -> int:
    """Return the PRN as an int, or stop when no E1 code exists for it."""
    prn = int(prn)
    if not FIRST_PRN <= prn <= LAST_PRN:
        raise ValueError(f"E1 PRN must be {FIRST_PRN} to {LAST_PRN} (ICD 3.6); got {prn}")
    return prn


def _hex_bits(text: str, count: int) -> np.ndarray:
    """
    First `count` chips of an ICD hex string as 0/1 bits.

    The first chip in time is the most significant bit of the first hex symbol (ICD 3.4.2).
    CS25_1 has 25 chips, so its last hex symbol carries three fill zeros that are dropped here.
    """
    bits = "".join(format(int(symbol, 16), "04b") for symbol in text)
    return np.array([int(b) for b in bits[:count]], dtype=np.int8)


def _bits_to_signs(bits: np.ndarray) -> np.ndarray:
    """Logic 0 -> +1, logic 1 -> -1, as a read-only int8 array (the caches share it)."""
    signs = (1 - 2 * bits.astype(np.int8)).astype(np.int8)
    signs.setflags(write=False)
    return signs


@cache
def _primary(component: str, prn: int) -> np.ndarray:
    """Primary code of one component, converted once and cached."""
    text = load_code_tables()["primary_hex"][component][str(prn)]
    return _bits_to_signs(_hex_bits(text, PRIMARY_CODE_LENGTH))


def generate_data_code(prn: int) -> np.ndarray:
    """E1-B primary code: 4092 chips of +1 and -1, int8, read-only."""
    return _primary("E1B", _check_prn(prn))


def generate_pilot_code(prn: int) -> np.ndarray:
    """E1-C primary code: 4092 chips of +1 and -1, int8, read-only."""
    return _primary("E1C", _check_prn(prn))


@lru_cache(maxsize=1)
def pilot_secondary_code() -> np.ndarray:
    """CS25_1: the 25-chip E1-C secondary code, the same for every satellite (ICD Table 22)."""
    text = load_code_tables()["secondary"]["CS25_1_hex"]
    return _bits_to_signs(_hex_bits(text, PILOT_SECONDARY_LENGTH))
