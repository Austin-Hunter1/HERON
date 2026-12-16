"""
Galileo I/NAV -- the navigation message on E1-B (Phase P4 of `docs/GAL_E1_PORT_PLAN.md`).

The method is that of the F/NAV decoder (`fnav.py`): find the page in a stream of soft
symbols, correct the polarity, undo the channel code, check the CRC, read the fields,
and join the words into one ephemeris.  The convolutional code, the CRC-24Q and the
field reader are the same parts; only the page structure is different.

Source: Galileo OS SIS ICD Issue 2.2 (November 2025).  Every number below comes from
it; the section or table is given at each constant.

    page part   250 symbols at 250 sps = 1 s (ICD 4.3.2, Table 37)
                10 sync symbols (not coded) + 240 coded symbols
    coded       120 bits -> rate 1/2, K = 7 convolutional code (G2 inverted, Table 26)
                -> 240 symbols, then a 30 x 8 block interleaver (Table 27)
    nominal     an even part, then an odd part 1 s later on the same component
    page        ("vertical page", Table 38).  The 24-bit CRC covers both parts.
    E1-B even   even/odd = 0 (1) + page type (1) + data 1/2 (112) + tail (6)
    E1-B odd    even/odd = 1 (1) + page type (1) + data 2/2 (16) + OSNMA (40)
                + SAR (22) + spare (2) + CRC (24) + SSP (8) + tail (6)
    word        data 1/2 + data 2/2 = 128 bits; the first 6 bits are the word type
    ephemeris   words 1, 2, 3 and 4 with one IOD_nav (Tables 42 to 45); word 5 gives
                BGD, health, data validity and GST (Table 46)

Alert pages (page type 1, Table 39) carry a "horizontal" CRC over E5b-I and E1-B
together.  An E1-only receiver cannot check it, so this decoder does not keep alert
pages.

Time (ICD 4.1.5 and 5.1.2): the TOW and WN of a word refer to "the leading edge of the
first chip of the first code sequence of the first page symbol" of the page that holds
them.  The first page symbol is the first sync symbol of the even part, which is the
`symbol_index` of an `InavPage`.  Thus `TOW_REFERENCE_OFFSET_SYMBOLS` is 0.  Galileo
System Time runs with GPS time and GST week 0 starts at GPS week 1024, so the GPS week
is ``WN + 1024`` (the same offset as F/NAV).  The GGTO (word 10) is not applied.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import pairwise

import numpy as np

from . import fnav
from . import primitives as prim

# --- page part structure (ICD 4.3.2, Table 37, Table 38) -----------------------------

SYNC_PATTERN = "0101100000"
"""The I/NAV synchronisation pattern, not coded (ICD 4.3.2.1)."""

SYNC_SYMBOLS = len(SYNC_PATTERN)  # 10
CODED_SYMBOLS = 240
PART_SYMBOLS = SYNC_SYMBOLS + CODED_SYMBOLS  # 250 = 1 s
PAGE_SYMBOLS = 2 * PART_SYMBOLS  # 500 = 2 s, even part then odd part
SYMBOL_PERIOD_MS = 4  # 250 symbols per second on E1-B
PAGE_DURATION_S = PAGE_SYMBOLS * SYMBOL_PERIOD_MS * 1e-3

PART_BITS = 120  # each page part before coding, tail included
TAIL_BITS = 6
WORD_BITS = 128

INTERLEAVER_COLUMNS = 30  # Table 27: n columns (written) x k rows (read)
INTERLEAVER_ROWS = 8

# Bit spans inside the 120 bits of each part, 0-based and end-exclusive (Table 38).
EVEN_DATA = slice(2, 114)  # data 1/2, 112 bits
ODD_DATA = slice(2, 18)  # data 2/2, 16 bits
ODD_OSNMA = slice(18, 58)
ODD_SAR = slice(58, 80)
ODD_CRC = slice(82, 106)
ODD_SSP = slice(106, 114)
EVEN_CRC_COVERED = slice(0, 114)  # even/odd, page type, data 1/2
ODD_CRC_COVERED = slice(0, 82)  # even/odd, page type, data 2/2, OSNMA, SAR, spare

NOMINAL_PAGE_TYPE = 0
ALERT_PAGE_TYPE = 1

TOW_REFERENCE_OFFSET_SYMBOLS = 0
"""
Symbols from `InavPage.symbol_index` to the instant that the TOW of the word refers to.

ICD 4.1.5 and 5.1.2: the TOW is measured at the leading edge of the first chip of the
first code sequence of the first page symbol.  The first page symbol is the first sync
symbol of the even page part, which is `symbol_index`.  The GST of that instant is
``(WN, TOW)``; each later symbol adds `SYMBOL_PERIOD_MS`.
"""

GST_WEEK_TO_GPS_WEEK = fnav.GST_WEEK_TO_GPS_WEEK
"""GST week 0 starts at the start of GPS week 1024 (ICD 5.1.2), as for F/NAV."""

# Secondary synchronisation pattern (ICD 5.1.9.5, Table 85): the plain 8 bits before
# the tail on E1-B.  The index cycles 1, 2, 3 with GST: (GST0 + 1 s) modulo 6 s.
SSP_PLAIN = {1: "00000100", 2: "00101011", 3: "00101111"}

# Word type 0 holds valid WN and TOW only when its 'Time' field is binary 10 (Table 54).
WORD0_TIME_VALID = 2

EPHEMERIS_WORDS = (1, 2, 3, 4)
STATUS_WORD = 5
GST_WORD_TYPES = (0, 5, 6)
"""Word types with a TOW field.  Word 6 has no WN; words 0 and 5 have both."""

_SYNC_PM1 = np.array([1.0 - 2.0 * int(c) for c in SYNC_PATTERN])

DEFAULT_SYNC_SCORE = fnav.DEFAULT_SYNC_SCORE
"""
A sync hit must score this share of the largest score the pattern can give before the
decoder spends a Viterbi run on it.  The same rule as F/NAV: the CRC decides, this only
keeps the work small.
"""


# ---------------------------------------------------------------------------
# Channel coding (ICD 4.1.4)
# ---------------------------------------------------------------------------


def interleave(symbols: np.ndarray) -> np.ndarray:
    """
    Write 30 columns of 8 symbols, read row by row (ICD Table 27).

    This is the F/NAV interleaver with the I/NAV size.  The ICD Annex D.2 example
    checks it in the tests.
    """
    symbols = np.asarray(symbols)
    if len(symbols) != CODED_SYMBOLS:
        raise ValueError(f"the interleaver takes {CODED_SYMBOLS} symbols, got {len(symbols)}")
    return symbols.reshape(INTERLEAVER_COLUMNS, INTERLEAVER_ROWS).T.reshape(-1).copy()


def deinterleave(symbols: np.ndarray) -> np.ndarray:
    """Inverse of `interleave`."""
    symbols = np.asarray(symbols)
    if len(symbols) != CODED_SYMBOLS:
        raise ValueError(f"the deinterleaver takes {CODED_SYMBOLS} symbols, got {len(symbols)}")
    return symbols.reshape(INTERLEAVER_ROWS, INTERLEAVER_COLUMNS).T.reshape(-1).copy()


def convolutional_encode(part_bits: np.ndarray) -> np.ndarray:
    """
    The 240 coded symbols (0/1) of one 120-bit page part, before the interleaver.

    G1 first, then G2 inverted (ICD Table 26 and the note to Figure 13).  The register
    starts at zero for each part, as the tail bits of the previous part leave it.
    """
    bits = np.asarray(part_bits, dtype=np.uint8)
    if len(bits) != PART_BITS:
        raise ValueError(f"a page part is {PART_BITS} bits before coding, got {len(bits)}")
    coded = prim.convolutional_encode(bits, initial_state=0)
    coded[1::2] ^= 1
    return coded


def encode_part(part_bits: np.ndarray) -> np.ndarray:
    """
    The 250 transmitted symbols (0/1) of one page part: the encoder side, for tests.

    Order: convolutional code, interleaver, and the sync pattern in front.
    """
    sync = np.array([int(c) for c in SYNC_PATTERN], dtype=np.uint8)
    return np.concatenate([sync, interleave(convolutional_encode(part_bits))])


def encode_page(even_bits: np.ndarray, odd_bits: np.ndarray) -> np.ndarray:
    """The 500 transmitted symbols (0/1) of a nominal page: even part, then odd part."""
    return np.concatenate([encode_part(even_bits), encode_part(odd_bits)])


soft_symbols = fnav.soft_symbols
"""0/1 symbols to +/-1 soft values (0 is +1), shared with F/NAV."""


def decode_coded_symbols(coded_soft: np.ndarray) -> np.ndarray:
    """
    The 120 bits of one page part from its 240 received coded symbols (soft, after sync).

    Undoes the interleaver, un-inverts G2 (a sign flip of every second soft value), and
    runs the shared Viterbi decoder from the zero state of a part start.  The CRC, not
    this function, says whether the result is right.
    """
    deinterleaved = deinterleave(np.asarray(coded_soft, dtype=float))
    deinterleaved[1::2] *= -1.0
    return prim.ViterbiDecoder().decode(deinterleaved, initial_state=0).bits


# ---------------------------------------------------------------------------
# Word layouts -- (start bit, width, signed, scale), 1-based within the 128-bit
# word, as `prim.unpack_field` reads them.  ICD Tables 42 to 47, 51 and 54; the
# scale factors are from Tables 67, 69, 70, 72, 74, 75, 76, 80, 83 and 92.
# ---------------------------------------------------------------------------

WORD_TYPE_FIELD = (1, 6, False, 1.0)

FIELDS: dict[int, dict[str, tuple[int, int, bool, float]]] = {
    0: {
        "time": (7, 2, False, 1.0),
        "wn": (97, 12, False, 1.0),
        "tow": (109, 20, False, 1.0),
    },
    1: {
        "iod_nav": (7, 10, False, 1.0),
        "t0e": (17, 14, False, 60.0),
        "M0": (31, 32, True, 2.0**-31),
        "e": (63, 32, False, 2.0**-33),
        "sqrt_a": (95, 32, False, 2.0**-19),
    },
    2: {
        "iod_nav": (7, 10, False, 1.0),
        "Omega0": (17, 32, True, 2.0**-31),
        "i0": (49, 32, True, 2.0**-31),
        "omega": (81, 32, True, 2.0**-31),
        "i_dot": (113, 14, True, 2.0**-43),
    },
    3: {
        "iod_nav": (7, 10, False, 1.0),
        "Omega_dot": (17, 24, True, 2.0**-43),
        "deln": (41, 16, True, 2.0**-43),
        "Cuc": (57, 16, True, 2.0**-29),
        "Cus": (73, 16, True, 2.0**-29),
        "Crc": (89, 16, True, 2.0**-5),
        "Crs": (105, 16, True, 2.0**-5),
        "sisa_e1e5b": (121, 8, False, 1.0),
    },
    4: {
        "iod_nav": (7, 10, False, 1.0),
        "svid": (17, 6, False, 1.0),
        "Cic": (23, 16, True, 2.0**-29),
        "Cis": (39, 16, True, 2.0**-29),
        "t0c": (55, 14, False, 60.0),
        "af0": (69, 31, True, 2.0**-34),
        "af1": (100, 21, True, 2.0**-46),
        "af2": (121, 6, True, 2.0**-59),
    },
    5: {
        "ai0": (7, 11, False, 2.0**-2),
        "ai1": (18, 11, True, 2.0**-8),
        "ai2": (29, 14, True, 2.0**-15),
        "iono_flags": (43, 5, False, 1.0),
        "bgd_e1e5a": (48, 10, True, 2.0**-32),
        "bgd_e1e5b": (58, 10, True, 2.0**-32),
        "e5b_hs": (68, 2, False, 1.0),
        "e1b_hs": (70, 2, False, 1.0),
        "e5b_dvs": (72, 1, False, 1.0),
        "e1b_dvs": (73, 1, False, 1.0),
        "wn": (74, 12, False, 1.0),
        "tow": (86, 20, False, 1.0),
    },
    6: {
        "a0_utc": (7, 32, True, 2.0**-30),
        "a1_utc": (39, 24, True, 2.0**-50),
        "dt_ls": (63, 8, True, 1.0),
        "t0t": (71, 8, False, 3600.0),
        "wn0t": (79, 8, False, 1.0),
        "wn_lsf": (87, 8, False, 1.0),
        "dn": (95, 3, False, 1.0),
        "dt_lsf": (98, 8, True, 1.0),
        "tow": (106, 20, False, 1.0),
    },
    10: {
        "iod_a": (7, 4, False, 1.0),
        "a0g": (87, 16, True, 2.0**-35),
        "a1g": (103, 12, True, 2.0**-51),
        "t0g": (115, 8, False, 3600.0),
        "wn0g": (123, 6, False, 1.0),
    },
}


def parse_word(word: np.ndarray) -> dict[str, float]:
    """
    The named fields of one 128-bit word, scaled.  The CRC is not checked here.

    An unknown word type gives an empty dict.  Word 0 keeps `wn` and `tow` only when
    its 'Time' field says they are valid (ICD Table 54), so that a caller cannot take
    a time from a spare word by mistake.
    """
    word_type = int(prim.unpack_field(word, *WORD_TYPE_FIELD[:2]))
    if word_type not in FIELDS:
        return {}
    fields = {
        name: prim.unpack_field(word, start, width, signed=signed, scale=scale)
        for name, (start, width, signed, scale) in FIELDS[word_type].items()
    }
    if word_type == 0 and int(fields["time"]) != WORD0_TIME_VALID:
        del fields["wn"], fields["tow"]
    return fields


def build_word(word_type: int, values: dict[str, float] | None = None) -> np.ndarray:
    """
    The 128 bits of a word of `word_type` with `values`: the encoder side, for tests.

    It reads the same `FIELDS` table as the parser, so a test cannot pass by agreeing
    with a second copy of the layout.  A value is divided by its scale and rounded;
    fields not given are zero.
    """
    bits = np.zeros(WORD_BITS, dtype=np.uint8)
    bits[:6] = prim.bits_from_int(word_type, 6)
    for name, value in (values or {}).items():
        start, width, signed, scale = FIELDS[word_type][name]
        raw = round(value / scale)
        low, high = (-(1 << (width - 1)), (1 << (width - 1)) - 1) if signed else (0, (1 << width) - 1)
        if not low <= raw <= high:
            raise ValueError(f"{name}={value} does not fit in {width} bits")
        bits[start - 1 : start - 1 + width] = prim.bits_from_int(raw & ((1 << width) - 1), width)
    return bits


def build_page(
    word: np.ndarray,
    *,
    ssp: int = 1,
    osnma: np.ndarray | None = None,
    sar: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """
    The even and odd 120-bit parts of a nominal E1-B page that carries `word`.

    The encoder side, for tests (ICD Table 38): the word is split 112 + 16, the CRC-24Q
    covers both parts up to the spare bits, and the SSP and the tail follow the CRC.
    `ssp` is 1, 2 or 3 (Table 85); OSNMA and SAR are zero unless given.
    """
    word = np.asarray(word, dtype=np.uint8)
    if len(word) != WORD_BITS:
        raise ValueError(f"a word is {WORD_BITS} bits, got {len(word)}")
    even = np.zeros(PART_BITS, dtype=np.uint8)
    odd = np.zeros(PART_BITS, dtype=np.uint8)
    even[0], odd[0] = 0, 1
    even[1] = odd[1] = NOMINAL_PAGE_TYPE
    even[EVEN_DATA] = word[:112]
    odd[ODD_DATA] = word[112:]
    if osnma is not None:
        odd[ODD_OSNMA] = osnma
    if sar is not None:
        odd[ODD_SAR] = sar
    covered = np.concatenate([even[EVEN_CRC_COVERED], odd[ODD_CRC_COVERED]])
    odd[ODD_CRC] = prim.bits_from_int(prim.crc24q(covered), 24)
    odd[ODD_SSP] = [int(c) for c in SSP_PLAIN[ssp]]
    return even, odd


# ---------------------------------------------------------------------------
# Finding and decoding pages in a stream
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InavPage:
    """One CRC-checked nominal page (even part and odd part) and where it started."""

    word_type: int
    bits: np.ndarray
    """The 128-bit data word: data 1/2 (even part) joined to data 2/2 (odd part)."""

    symbol_index: int
    """
    Index in the stream of the first sync symbol of the EVEN page part.  The TOW of a
    word refers to this symbol (`TOW_REFERENCE_OFFSET_SYMBOLS`, ICD 4.1.5 and 5.1.2).
    """

    inverted: bool
    fields: dict[str, float]
    ssp: int = 0
    """The SSP configuration (1, 2 or 3, ICD Table 85), or 0 for another pattern."""

    osnma: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.uint8), repr=False)
    """The 40 OSNMA bits of the odd part (not used here; kept for later work)."""


@dataclass
class InavDecodeResult:
    """The pages found in one symbol stream."""

    pages: list[InavPage]
    inverted: bool

    @property
    def synced(self) -> bool:
        """True when at least one page passed the CRC."""
        return bool(self.pages)

    @property
    def frames(self) -> list[InavPage]:
        """The pages, under the name notebook 02 uses for the units of every format."""
        return self.pages

    @property
    def word_types(self) -> list[int]:
        """The word types found, sorted, each once."""
        return sorted({p.word_type for p in self.pages})

    def of_type(self, word_type: int) -> list[InavPage]:
        """The pages that carry a word of `word_type`, in stream order."""
        return [p for p in self.pages if p.word_type == word_type]

    def gst_pages(self) -> list[InavPage]:
        """The pages that carry a valid TOW (words 0 with Time = 10, 5 and 6), in order."""
        return [p for p in self.pages if "tow" in p.fields]

    def sow_is_consistent(self) -> bool:
        """
        Do the times of week of all GST-carrying words agree with the symbol spacing?

        Two such words that are `n` symbols apart must differ by `n * 4 ms` in TOW.  A
        page put at the wrong place, or symbols lost in tracking, breaks it.  With fewer
        than two such words there is nothing to compare, and the answer is True.
        """
        timed = self.gst_pages()
        for earlier, later in pairwise(timed):
            expected = (later.symbol_index - earlier.symbol_index) * SYMBOL_PERIOD_MS * 1e-3
            if abs((later.fields["tow"] - earlier.fields["tow"]) - expected) > 1e-6:
                return False
        return True


def _ssp_index(ssp_bits: np.ndarray) -> int:
    """The SSP configuration number of 8 plain bits, or 0 when no configuration matches."""
    text = "".join(str(int(b)) for b in ssp_bits)
    return next((k for k, v in SSP_PLAIN.items() if v == text), 0)


class _PartCache:
    """
    Decoded page parts, keyed by start and sign.

    A start can be the odd part of one candidate and the even part of the next, so a
    cache saves the second Viterbi run.
    """

    def __init__(self, soft: np.ndarray) -> None:
        self.soft = soft
        self._parts: dict[tuple[int, float], np.ndarray] = {}

    def bits(self, start: int, sign: float) -> np.ndarray:
        """The 120 decoded bits of the part that starts at `start`, read with `sign`."""
        key = (start, sign)
        if key not in self._parts:
            window = sign * self.soft[start + SYNC_SYMBOLS : start + PART_SYMBOLS]
            self._parts[key] = decode_coded_symbols(window)
        return self._parts[key]


def _decode_page_at(parts: _PartCache, start: int, sign: float) -> InavPage | None:
    """The nominal page whose even part starts at `start`, or None when the CRC fails."""
    even = parts.bits(start, sign)
    if even[0] != 0 or even[1] != NOMINAL_PAGE_TYPE:
        return None
    odd = parts.bits(start + PART_SYMBOLS, sign)
    if odd[0] != 1 or odd[1] != NOMINAL_PAGE_TYPE:
        return None
    covered = np.concatenate([even[EVEN_CRC_COVERED], odd[ODD_CRC_COVERED]])
    if prim.crc24q(covered) != prim.int_from_bits(odd[ODD_CRC]):
        return None
    word = np.concatenate([even[EVEN_DATA], odd[ODD_DATA]])
    return InavPage(
        word_type=int(prim.unpack_field(word, *WORD_TYPE_FIELD[:2])),
        bits=word,
        symbol_index=start,
        inverted=sign < 0,
        fields=parse_word(word),
        ssp=_ssp_index(odd[ODD_SSP]),
        osnma=odd[ODD_OSNMA].copy(),
    )


def decode(
    soft: np.ndarray,
    *,
    min_sync_score: float = DEFAULT_SYNC_SCORE,
) -> InavDecodeResult:
    """
    Every CRC-valid nominal page in a stream of 250 sps E1-B soft symbols.

    Input: `utils.nav.symbols.extract(outputs, "GAL_E1").soft`, one symbol per 4 ms.
    Candidates are the offsets where the 10-symbol sync pattern correlates strongly in
    either polarity.  The sign of the correlation sets the polarity of the whole page
    (both parts); the even part must say "even" and the odd part, 250 symbols later,
    "odd", and the CRC over both must pass.  Pages do not overlap.  Where no page
    passes, the result is empty: nothing is guessed.
    """
    soft = np.asarray(soft, dtype=float)
    if len(soft) < PAGE_SYMBOLS:
        return InavDecodeResult([], False)
    last_start = len(soft) - PAGE_SYMBOLS
    window = np.lib.stride_tricks.sliding_window_view(soft, SYNC_SYMBOLS)[: last_start + 1]
    correlation = window @ _SYNC_PM1
    scale = np.abs(window).sum(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        score = np.where(scale > 0, correlation / scale, 0.0)
    parts = _PartCache(soft)
    pages: list[InavPage] = []
    next_free = 0
    for start in np.flatnonzero(np.abs(score) >= min_sync_score):
        if start < next_free:
            continue
        page = _decode_page_at(parts, int(start), 1.0 if score[start] > 0 else -1.0)
        if page is not None:
            pages.append(page)
            next_free = int(start) + PAGE_SYMBOLS
    inverted = sum(p.inverted for p in pages) > len(pages) / 2
    return InavDecodeResult(pages, inverted)


# ---------------------------------------------------------------------------
# One ephemeris from words 1 to 5
# ---------------------------------------------------------------------------


def complete_sets(result: InavDecodeResult) -> list[dict[int, InavPage]]:
    """
    Every set of words 1, 2, 3 and 4 that share one IOD_nav, oldest first.

    A set mixes words from different uploads if the IODs differ, and an orbit built
    from such a mix is wrong without any sign of it (the rule of `fnav.complete_sets`).
    """
    by_iod: dict[int, dict[int, InavPage]] = {}
    for page in result.pages:
        if page.word_type in EPHEMERIS_WORDS:
            iod = int(page.fields["iod_nav"])
            by_iod.setdefault(iod, {})[page.word_type] = page
    return [s for s in by_iod.values() if all(t in s for t in EPHEMERIS_WORDS)]


def assemble_ephemeris(result: InavDecodeResult, sat_id: str):
    """
    A `GalEphemeris` (``nav_message="INAV"``) from the latest complete set, or None.

    The orbit and the clock come from words 1 to 4 with one IOD_nav.  Word 5 gives
    BGD(E1,E5a), BGD(E1,E5b), the E1-B health (HS, DVS) and the GST week; the latest
    word 5 in the stream is used, because word 5 has no IOD (ICD 5.1.9.2 note).  None
    when no complete set exists, or when no word 5 gives the week.
    """
    from .ephemeris import GalEphemeris

    sets = complete_sets(result)
    status = result.of_type(STATUS_WORD)
    if not sets or not status:
        return None
    chosen = max(sets, key=lambda s: max(p.symbol_index for p in s.values()))
    w1, w2, w3, w4 = (chosen[t].fields for t in EPHEMERIS_WORDS)
    w5 = status[-1].fields
    return GalEphemeris(
        sat_id=sat_id,
        week=int(w5["wn"]) + GST_WEEK_TO_GPS_WEEK,
        toe=w1["t0e"],
        sqrt_a=w1["sqrt_a"],
        e=w1["e"],
        i0=w2["i0"],
        i_dot=w2["i_dot"],
        Omega0=w2["Omega0"],
        Omega_dot=w3["Omega_dot"],
        omega=w2["omega"],
        M0=w1["M0"],
        deln=w3["deln"],
        Cuc=w3["Cuc"],
        Cus=w3["Cus"],
        Crc=w3["Crc"],
        Crs=w3["Crs"],
        Cic=w4["Cic"],
        Cis=w4["Cis"],
        toc=w4["t0c"],
        af0=w4["af0"],
        af1=w4["af1"],
        af2=w4["af2"],
        iode=int(w1["iod_nav"]),
        health=int(w5["e1b_hs"]),
        bgd_e1e5a=w5["bgd_e1e5a"],
        bgd_e1e5b=w5["bgd_e1e5b"],
        data_valid=int(w5["e1b_dvs"]) == 0,
        nav_message="INAV",
    )
