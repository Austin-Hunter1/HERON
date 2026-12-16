"""
The GPS week of a collect, taken from the navigation message (D-108).

Notebook 02 used to take the week from the collect id (the file name) and only the
time of week from the signal. The file name comes from the recorder's wall clock,
and on the payload that clock is not disciplined to GNSS: on 2026-11-16 the NUC
clock was 3 d 20 h behind, the collect id named the wrong week, and every
pseudorange was days too long. The satellites send the week themselves, so this
module reads it from them and keeps the collect id only as a fallback.

Where each message keeps its week, and how it maps to the GPS week:

    LNAV      subframe 1, 10 bits     GPS week mod 1024: the full week is the one
                                      nearest the collect id's week with that
                                      remainder (the collect id is never 512
                                      weeks wrong)
    CNAV      type 10, 13 bits        GPS week
    CNAV-2    subframe 2, 13 bits     GPS week (the decoded ephemeris)
    F/NAV     page 1                  GST week; the decoder adds 1024 already
    I/NAV     word 5 / ephemeris      GST week; the decoder adds 1024 already
    B-CNAV2   type 10                 BDT week; + 1356 (BDT week 0 is GPS week 1356)
    B-CNAV1   subframe 2              BDT week; + 1356

BDT runs 14 s behind GPS time, so in the last 14 s of a GPS week the BDT week is
one less. The vote below takes the most common week, and the time of week that
goes with it is decoded too, so a satellite caught in those 14 s does not move
the result.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from . import time_systems

LNAV_WEEK_MODULUS = 1024
"""LNAV sends the GPS week modulo 1024 (IS-GPS-200, 20.3.3.3.1.1)."""

BDT_WEEK_0_IN_GPS_WEEKS = (time_systems.BDT_EPOCH - time_systems.GPS_EPOCH).days // 7
"""BDT week 0 starts 2006-01-01, in GPS week 1356."""

BEIDOU_FORMATS = ("B-CNAV2", "B-CNAV1")
"""The formats whose ephemeris carries a BDT week."""

GPS_WEEK_EPHEMERIS_FORMATS = ("CNAV-2", "F/NAV", "I/NAV")
"""The formats whose decoded ephemeris already carries the GPS week."""


@dataclass(frozen=True)
class WeekDecision:
    """The week that notebook 02 uses, and why."""

    week: int
    source: str
    """"signal" when the satellites gave it, "collect id" when none did."""
    collect_week: int
    by_satellite: dict[str, int] = field(default_factory=dict)
    """The full GPS week that each satellite decoded."""
    notes: list[str] = field(default_factory=list)
    """Plain-text warnings for the notebook to print."""

    @property
    def collect_id_offset_weeks(self) -> int:
        """Signal week minus collect-id week: not zero means the file name is wrong."""
        return self.week - self.collect_week


def full_lnav_week(week_mod_1024: int, near_week: int) -> int:
    """
    The full GPS week with remainder `week_mod_1024` that is nearest `near_week`.

    Why nearest: the 10-bit LNAV week rolls over every 19.6 years, and the collect
    id, even when it is wrong by days or weeks, is never wrong by ten years.
    """
    if not 0 <= week_mod_1024 < LNAV_WEEK_MODULUS:
        raise ValueError(f"an LNAV week must be 0 to 1023, got {week_mod_1024}")
    base = near_week - (near_week % LNAV_WEEK_MODULUS) + week_mod_1024
    candidates = (base - LNAV_WEEK_MODULUS, base, base + LNAV_WEEK_MODULUS)
    return min(candidates, key=lambda w: abs(w - near_week))


def satellite_weeks(message_format: str, decodes: dict, decoded_ephemerides: dict,
                    collect_week: int) -> dict[str, int]:
    """
    The full GPS week that each satellite sent, for the satellites that sent one.

    `decodes` and `decoded_ephemerides` are notebook 02's section 4 dictionaries
    (sat id -> decode result, sat id -> ephemeris). A satellite whose message with
    the week did not pass its check is left out.
    """
    from .nav import cnav, lnav

    weeks: dict[str, int] = {}
    if message_format == "CNAV":
        for sid, result in decodes.items():
            tens = result.of_type(10) if result is not None and result.synced else []
            if tens:
                weeks[sid] = cnav.parse_type_10(tens[-1]).week
    elif message_format == "LNAV":
        for sid, result in decodes.items():
            ones = result.of_id(1) if result is not None and result.synced else []
            if ones:
                weeks[sid] = full_lnav_week(lnav.parse_subframe_1(ones[-1]).week, collect_week)
    elif message_format in BEIDOU_FORMATS:
        weeks = {sid: int(eph.week) + BDT_WEEK_0_IN_GPS_WEEKS for sid, eph in decoded_ephemerides.items()}
    elif message_format in GPS_WEEK_EPHEMERIS_FORMATS:
        weeks = {sid: int(eph.week) for sid, eph in decoded_ephemerides.items()}
    else:
        raise ValueError(f"no week rule for message format {message_format!r}")
    return weeks


def decide_week(by_satellite: dict[str, int], collect_week: int) -> WeekDecision:
    """
    The week to use: the most common decoded week, else the collect id's week.

    The notes say when satellites disagree (a bad decode) and when the signal
    and the collect id disagree (a wrong recorder clock). In the second case the
    receive time, which notebook 02 still takes from the collect id, is wrong by
    the same amount, so the note says to rename the collect.
    """
    if not by_satellite:
        return WeekDecision(
            collect_week, "collect id", collect_week, {},
            [("No satellite decoded its week number, so the week comes from the collect "
              "id. Check it: the recorder clock names the file.")])
    counts = Counter(by_satellite.values()).most_common()
    week = counts[0][0]
    notes = []
    if len(counts) > 1:
        odd = ", ".join(f"{sid} ({w})" for sid, w in sorted(by_satellite.items()) if w != week)
        notes.append(f"Most satellites decoded week {week}; these did not: {odd}.")
    if week != collect_week:
        days = 7 * (week - collect_week)
        notes.append(
            f"The signal says GPS week {week}; the collect id says week {collect_week} "
            f"({days:+d} days or more). The week is taken from the signal, but the receive "
            "time still comes from the collect id, so the pseudoranges are wrong until "
            "the collect is renamed to the time its samples start.")
    return WeekDecision(week, "signal", collect_week, dict(by_satellite), notes)
