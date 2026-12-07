"""
Tests for `utils.decoded_week` (D-108): notebook 02 takes the GPS week from the signal.

The case that made this module: on 2026-11-16 the payload NUC clock was 3 d 20 h
behind, so the collect id named GPS week 2444 while every satellite sent week 2445.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pytest

from utils import decoded_week
from utils.nav import cnav, lnav


@dataclass
class _FakeResult:
    """The two methods of a decode result that decoded_week reads."""

    messages: list
    synced: bool = True

    def of_type(self, message_type):
        return [m for m in self.messages if m.message_type == message_type]

    def of_id(self, subframe_id):
        return [m for m in self.messages if m.subframe_id == subframe_id]


@dataclass
class _FakeEphemeris:
    week: int


def _cnav_type_10(prn: int, week: int) -> cnav.CnavMessage:
    """A CRC-valid type 10 message whose 13-bit week field holds `week`."""
    bits = cnav.set_field(cnav.build_message(prn=prn, message_type=10, tow_count=24_783), 39, 13, week)
    return cnav.CnavMessage(prn=prn, message_type=10, tow_count=24_783, alert=False, bits=bits,
                            symbol_index=0, message_duration_s=6.0)


def _lnav_subframe_1(week_mod_1024: int) -> lnav.LnavSubframe:
    """Subframe 1 with the 10-bit week field (bits 61-70) set."""
    bits = lnav.set_field(np.zeros(300, dtype=np.uint8), 61, 10, week_mod_1024)
    return lnav.LnavSubframe(subframe_id=1, tow_count=0, bits=bits, symbol_index=0,
                             alert=False, anti_spoof=False)


def test_cnav_week_comes_from_type_10():
    """The full 13-bit CNAV week is used as sent."""
    decodes = {"G03": _FakeResult([_cnav_type_10(3, 2445)]), "G04": _FakeResult([_cnav_type_10(4, 2445)])}
    assert decoded_week.satellite_weeks("CNAV", decodes, {}, collect_week=2444) == {"G03": 2445, "G04": 2445}


def test_cnav_satellite_without_type_10_is_left_out():
    """A channel that never sent type 10 (or did not sync) gives no week."""
    decodes = {"G03": _FakeResult([_cnav_type_10(3, 2445)]), "G06": _FakeResult([], synced=False)}
    assert decoded_week.satellite_weeks("CNAV", decodes, {}, collect_week=2445) == {"G03": 2445}


def test_lnav_week_is_unrolled_near_the_collect_week():
    """LNAV sends the week mod 1024; the collect id picks the 1024-week era."""
    decodes = {"G01": _FakeResult([_lnav_subframe_1(2445 % 1024)])}
    assert decoded_week.satellite_weeks("LNAV", decodes, {}, collect_week=2444) == {"G01": 2445}


@pytest.mark.parametrize("near, expected", [(2444, 2445), (2047, 2445), (2900, 2445), (1500, 1421)])
def test_full_lnav_week_takes_the_nearest_rollover(near, expected):
    """The full week has the decoded remainder and is the nearest one to the collect week."""
    assert decoded_week.full_lnav_week(2445 % 1024, near) == expected


def test_full_lnav_week_rejects_a_value_that_is_not_10_bits():
    """A value outside 0-1023 is a caller bug, not a week."""
    with pytest.raises(ValueError, match="0 to 1023"):
        decoded_week.full_lnav_week(1024, 2445)


def test_beidou_week_is_shifted_by_1356():
    """BDT week 1089 is GPS week 2445 (the 2026-11-16 decode)."""
    assert decoded_week.BDT_WEEK_0_IN_GPS_WEEKS == 1356
    weeks = decoded_week.satellite_weeks("B-CNAV2", {}, {"C20": _FakeEphemeris(1089)}, collect_week=2444)
    assert weeks == {"C20": 2445}


@pytest.mark.parametrize("fmt", ["F/NAV", "CNAV-2"])
def test_formats_with_a_gps_week_are_used_as_sent(fmt):
    """The F/NAV decoder already adds 1024; CNAV-2 sends the GPS week."""
    weeks = decoded_week.satellite_weeks(fmt, {}, {"E34": _FakeEphemeris(2445)}, collect_week=2444)
    assert weeks == {"E34": 2445}


def test_unknown_format_raises():
    """A new message format must get its own week rule."""
    with pytest.raises(ValueError, match="no week rule"):
        decoded_week.satellite_weeks("XNAV", {}, {}, collect_week=2445)


def test_decide_week_uses_the_signal_and_warns_about_the_collect_id():
    """The 2026-11-16 case: signal week 2445, collect id week 2444."""
    d = decoded_week.decide_week({"G03": 2445, "G04": 2445, "G09": 2445}, collect_week=2444)
    assert (d.week, d.source, d.collect_id_offset_weeks) == (2445, "signal", 1)
    assert any("collect id says week 2444" in n for n in d.notes)


def test_decide_week_takes_the_majority_and_names_the_odd_satellite():
    """One bad decode does not move the week; it is reported."""
    d = decoded_week.decide_week({"G03": 2445, "G04": 2445, "G09": 2301}, collect_week=2445)
    assert d.week == 2445
    assert any("G09 (2301)" in n for n in d.notes)


def test_decide_week_falls_back_to_the_collect_id():
    """With no decoded week the collect id is used, with a warning."""
    d = decoded_week.decide_week({}, collect_week=2445)
    assert (d.week, d.source) == (2445, "collect id")
    assert d.notes


def test_decide_week_is_quiet_when_all_agree():
    """No notes when the signal and the collect id agree."""
    d = decoded_week.decide_week({"G03": 2445}, collect_week=2445)
    assert d.notes == []
