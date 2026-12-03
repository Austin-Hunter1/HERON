"""
GPS signal catalog: Link, Signal, and the acquisition/tracking policies that
configure how each signal is acquired and tracked.

Terminology (see TODO_SIGNALS.md): a **link** is the RF carrier (L1, L2, L5);
a **signal** is a particular modulation on a link, for one constellation (GPS
L1 C/A, GPS L2C, GPS L5). A signal's carrier frequency can differ from its
link's nominal frequency for a BOC sidelobe -- not the case for any signal
built here yet, but `Signal.carrier_freq_hz` is independent of `Link` for when
it is.

A `Signal` subclass -- `GpsL1CA`, `GpsL2C`, `GpsL5`, `BdsB2a`, `BdsB1C`, `GalE5a` -- IS the class-based
definition of one signal: instantiating it for a PRN builds that satellite's
spreading-code components (see `utils.code_components`) into a `CodeSet`.
Acquisition and tracking are configured separately, in `ACQUISITION_POLICIES`
and `TRACKING_POLICIES` below, keyed by each signal's `signal_type_id` --
acquisition typically locks onto a single component (L2C acquires on CM alone
at 511.5 kcps, even though tracking later uses CM and CL together), and
discriminator/loop policy is a tracking-strategy choice independent of what
the signal itself is built of. Neither belongs on the signal definition.

What acquisition *cannot* locate is policy too.  A signal whose components
have unequal periods is only pinned modulo the shorter one, and the leftover
is resolved after the dwell rather than during it -- see `AcquisitionPolicy.
ambiguous_component`, `build_ambiguity_search` and
`resolve_acquisition_ambiguities`.  The plan itself is built per PRN because
it correlates that satellite's long code, but which component is ambiguous is
a property of how the signal is acquired, so it lives with the policy.
"""

from __future__ import annotations

import warnings
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import ClassVar, Iterable

import numpy as np

import gnss_tools.signals.gps_l1ca as gps_l1ca
import gnss_tools.signals.gps_l2c as gps_l2c
import gnss_tools.signals.gps_l5 as gps_l5

from . import ambiguity_resolution
from . import bds_b1c
from . import bds_b2a
from . import gps_l1c
from . import bpsk_acquisition
from . import gal_e1
from . import gal_e5a
from . import sample_streaming
from . import secondary_code
from . import tracking_channel
from .code_components import (
    Branch,
    CodeComponent,
    CodeSet,
    Subcarrier,
    SubcarrierKind,
    build_code_set,
)


class LinkId(StrEnum):
    L1 = "L1"
    L2 = "L2"
    L5 = "L5"


@dataclass(frozen=True)
class Link:
    """One RF carrier, shared by every signal modulated onto it."""

    id: LinkId
    nominal_freq_hz: float


LINKS: dict[LinkId, Link] = {
    LinkId.L1: Link(LinkId.L1, gps_l1ca.CARRIER_FREQ),
    LinkId.L2: Link(LinkId.L2, gps_l2c.CARRIER_FREQ),
    LinkId.L5: Link(LinkId.L5, gps_l5.CARRIER_FREQ),
}


def _symbol_period_ms(signal_module) -> int:
    """Data symbol duration in ms: 20 for L1 C/A and L2 CNAV, 10 for L5 CNAV."""
    period_ms = 1e3 / signal_module.DATA_SYMBOL_RATE
    if period_ms != int(period_ms):
        raise ValueError(f"symbol period {period_ms} ms is not a whole millisecond")
    return int(period_ms)


def _interleave(sequences: list[np.ndarray]) -> list[np.ndarray]:
    """
    Place each sequence on its own chip of a shared clock, zero elsewhere.

    L2C's CM and CL alternate chip by chip on the 1.023 Mcps combined clock
    (IS-GPS-200), so CM comes back as (CM_0, 0, CM_1, 0, ...) and CL as
    (0, CL_0, 0, CL_1, ...).  Stating every component on the signal's own chip
    axis is what lets one correlator serve every signal -- see
    `utils.code_components`.
    """
    stride = len(sequences)
    filled = []
    for offset, sequence in enumerate(sequences):
        padded = np.zeros(len(sequence) * stride, dtype=np.int8)
        padded[offset::stride] = sequence
        filled.append(padded)
    return filled


def _tiered_code(primary: np.ndarray, overlay: np.ndarray) -> np.ndarray:
    """
    Fold a tiered code into one long sequence: the primary repeated once per
    overlay chip, each repetition signed by that chip.

    Putting the overlay *in the replica* is what lets acquisition integrate across
    it instead of being broken by it -- and the resulting code phase then carries
    the overlay phase for free, since the position within the long code says which
    overlay chip is in play.
    """
    return np.concatenate([primary * int(sign) for sign in overlay]).astype(np.int8)


@dataclass(frozen=True)
class SignalOptions:
    """
    Choices that change how a signal is modelled, not what it is.

    `boc61`: model the BOC(6,1) part of the pilot (B1C QMBOC, L1C TMBOC).  `None`
    keeps the default of the signal.  Kept as a record so that new switches can
    join without a change to every caller.
    """

    boc61: bool | None = None


class Signal(ABC):
    """
    A particular signal definition on a link, for one satellite.

    Carries only what the signal *is*: which link it rides on, its carrier
    frequency, and its spreading code components (built fresh per PRN, since
    only the code sequences vary by satellite). Acquisition and tracking
    policy live outside this class entirely -- see `ACQUISITION_POLICIES`/
    `TRACKING_POLICIES` below.
    """

    signal_type_id: ClassVar[str]
    """Unique id for this signal type (constellation + signal), e.g. "GPS_L1CA".
    Matches the convention in submodules/gnss-tools/gnss_tools/signals/catalog.py.
    This is what the policy dictionaries below key on -- NOT `signal_id`, which
    is the per-satellite id ("G01") assigned below."""

    link: ClassVar[Link]
    carrier_freq_hz: ClassVar[float]
    tracking_code_rate_chips_per_sec: ClassVar[float]
    # Duration of one full pass through the primary code. Tiered-code
    # integration accumulates in units of it.
    primary_period_ms: ClassVar[int] = 1
    # First letter of the per-satellite id ("G01", "C01"): RINEX constellation
    # letter.  GPS is the default so that the GPS signals need no change.
    sat_id_prefix: ClassVar[str] = "G"
    # PRNs `build_signals` makes when the caller names none.
    default_prns: ClassVar[tuple[int, ...]] = tuple(range(1, 33))

    # BOC(6,1) toggle (D-077).  A signal that carries a BOC(6,1) part sets
    # `supports_boc61`, and says in `default_boc61` whether its plain class models
    # that part.  `boc61_enabled` is what THIS class models; `with_options` makes
    # a subclass that changes it.
    supports_boc61: ClassVar[bool] = False
    default_boc61: ClassVar[bool] = False
    boc61_enabled: ClassVar[bool] = False

    def __init__(self, prn: int) -> None:
        self.prn = prn
        self.signal_id = f"{self.sat_id_prefix}{prn:02d}"
        self.code_set: CodeSet = build_code_set(
            self._build_components(prn),
            chip_rate_hz=self.tracking_code_rate_chips_per_sec,
        )

    @classmethod
    def with_options(cls, options: "SignalOptions | None" = None) -> "type[Signal]":
        """
        The signal class that models `options`.

        Why a subclass: every function here takes a signal TYPE, so a variant that
        is a type needs no new argument anywhere.  The variant keeps
        `signal_type_id`, so the message tables and decoders, which key on it, stay
        valid.  When the options equal the default, `cls` itself comes back, so a
        default run is the same object as before the toggle existed.
        """
        wanted = None if options is None else options.boc61
        if wanted is None or wanted == cls.boc61_enabled:
            return cls
        if not cls.supports_boc61:
            raise ValueError(
                f"{cls.signal_type_id} has no BOC(6,1) part, so boc61={wanted} has no meaning"
            )
        return type(
            f"{cls.__name__}{'Wb' if wanted else 'Nb'}", (cls,), {"boc61_enabled": wanted}
        )

    @classmethod
    def variant_tag(cls) -> str:
        """
        "" for the default model; "wb" or "nb" (wide band, narrow band) otherwise.

        The tracking file name carries it, so a comparison run never overwrites
        the default file.
        """
        if cls.boc61_enabled == cls.default_boc61:
            return ""
        return "wb" if cls.boc61_enabled else "nb"

    @classmethod
    def policy_key(cls) -> str:
        """Key into the policy tables: the type id, plus the variant when there is one."""
        tag = cls.variant_tag()
        return f"{cls.signal_type_id}:{tag}" if tag else cls.signal_type_id

    @staticmethod
    @abstractmethod
    def _build_components(prn: int) -> list[CodeComponent]:
        """This signal's spreading code components for one PRN."""

    @property
    def component_names(self) -> tuple[str, ...]:
        return self.code_set.names

    @property
    def overlay_period_ms(self) -> int:
        """Modulus of the shared tiered-code counter; 0 when there is no overlay."""
        overlays = [c.overlay for c in self.code_set.components if c.overlay is not None]
        if not overlays:
            return 0
        return int(np.lcm.reduce([len(o) for o in overlays])) * self.primary_period_ms


class GpsL1CA(Signal):
    """GPS L1 C/A: one BPSK component, 1.023 Mcps Gold code."""

    signal_type_id = "GPS_L1CA"
    link = LINKS[LinkId.L1]
    carrier_freq_hz = gps_l1ca.CARRIER_FREQ
    tracking_code_rate_chips_per_sec = gps_l1ca.CODE_RATE
    primary_period_ms = 1

    @staticmethod
    def _build_components(prn: int) -> list[CodeComponent]:
        code = (1 - 2 * gps_l1ca.get_GPS_L1CA_code_sequence(prn)).astype(np.int8)
        return [
            CodeComponent(
                name="L1C/A", sequence=code, branch=Branch.Q,
                symbol_period_ms=_symbol_period_ms(gps_l1ca),
            )
        ]


class GpsL2C(Signal):
    """
    GPS L2C: CM and CL, time-division multiplexed chip by chip on the
    1.023 Mcps combined clock -- CM on even chips, CL on odd, each zero-filled
    on the other's.  Both ride the quadrature branch.
    """

    signal_type_id = "GPS_L2C"
    link = LINKS[LinkId.L2]
    carrier_freq_hz = gps_l2c.CARRIER_FREQ
    tracking_code_rate_chips_per_sec = gps_l2c.CODE_RATE_L2CLM
    # CM repeats every 20 ms; CL every 1.5 s.
    primary_period_ms = 20

    @staticmethod
    def _build_components(prn: int) -> list[CodeComponent]:
        code_cm = (1 - 2 * gps_l2c.get_GPS_L2CM_code_sequence(prn)).astype(np.int8)
        code_cl = (1 - 2 * gps_l2c.get_GPS_L2CL_code_sequence(prn)).astype(np.int8)
        cm, cl = _interleave([code_cm, code_cl])
        return [
            CodeComponent(
                name="L2CM", sequence=cm, branch=Branch.Q,
                symbol_period_ms=_symbol_period_ms(gps_l2c),
            ),
            # CL is the dataless pilot: no symbol period, so nothing caps its
            # coherent integration but Doppler.  Same branch as CM -- both sit in
            # quadrature to P(Y) -- which is what makes the carrier handover at
            # ambiguity resolution phase-continuous.
            CodeComponent(name="L2CL", sequence=cl, branch=Branch.Q),
        ]


class GpsL5(Signal):
    """
    GPS L5: I and Q, co-located on every chip and separated by carrier
    phase (a QPSK pair), at 10.23 Mcps. Each carries a Neuman-Hoffman overlay
    -- NH10 on I, NH20 on Q -- that advances one chip per 1 ms primary code
    period; NH10's period is exactly the 10 ms CNAV symbol, so locking NH20
    (the pilot) also gives symbol sync on I for free (see
    `utils.secondary_code`).
    """

    signal_type_id = "GPS_L5"
    link = LINKS[LinkId.L5]
    carrier_freq_hz = gps_l5.CARRIER_FREQ
    tracking_code_rate_chips_per_sec = gps_l5.CODE_RATE
    # 10230 chips at 10.23 Mcps -- the aligned correlator's existing interval
    # granularity, which is what makes tiered-code wipe-off cheap.
    primary_period_ms = 1

    @staticmethod
    def _build_components(prn: int) -> list[CodeComponent]:
        # NOTE: unlike the L1CA/L2C getters, these return float64 0/1 rather than int8.
        code_i = (1 - 2 * gps_l5.get_GPS_L5I_code_sequence(prn)).astype(np.int8)
        code_q = (1 - 2 * gps_l5.get_GPS_L5Q_code_sequence(prn)).astype(np.int8)
        overlay_i = (1 - 2 * gps_l5.NEUMAN_HOFFMAN_SEQ_L5I).astype(np.int8)
        overlay_q = (1 - 2 * gps_l5.NEUMAN_HOFFMAN_SEQ_L5Q).astype(np.int8)
        return [
            CodeComponent(
                name="L5I", sequence=code_i, branch=Branch.I, overlay=overlay_i,
                symbol_period_ms=_symbol_period_ms(gps_l5),
            ),
            # Q is the dataless pilot: no symbol period.  Opposite branch to I,
            # so moving the carrier loop between them would cost a quarter-cycle
            # re-pull -- which is why it starts on Q and stays there.
            CodeComponent(name="L5Q", sequence=code_q, branch=Branch.Q, overlay=overlay_q),
        ]


class BdsB2a(Signal):
    """
    BeiDou B2a (open service): a data component on I and a dataless pilot on
    Q, a QPSK pair at 10.23 Mcps with equal power (ICD Table 4-2).  Like
    GPS L5 it is two BPSK(10) codes 90 degrees apart, so the same correlator
    serves both.

    Each carries a secondary code that advances one chip per 1 ms primary
    period.  The data code ``00010`` is exactly one 5 ms symbol long, so the
    symbol edge is known once the pilot's 100-chip overlay is locked.  MEO
    and IGSO satellites send B2a (PRN 1 to 63); GEO satellites do not.
    """

    signal_type_id = "BDS_B2A"
    link = LINKS[LinkId.L5]
    carrier_freq_hz = bds_b2a.CARRIER_FREQ_HZ
    tracking_code_rate_chips_per_sec = bds_b2a.CODE_RATE_CHIPS_PER_SEC
    primary_period_ms = bds_b2a.PRIMARY_PERIOD_MS
    sat_id_prefix = "C"
    default_prns = tuple(range(bds_b2a.FIRST_PRN, bds_b2a.LAST_PRN + 1))

    @staticmethod
    def _build_components(prn: int) -> list[CodeComponent]:
        # The cached codes are read-only; the component gets its own copy.
        code_d = bds_b2a.generate_data_code(prn).copy()
        code_p = bds_b2a.generate_pilot_code(prn).copy()
        return [
            CodeComponent(
                name="B2aD", sequence=code_d, branch=Branch.I,
                overlay=bds_b2a.data_secondary_code(),
                symbol_period_ms=bds_b2a.DATA_SYMBOL_PERIOD_MS,
            ),
            # The pilot is dataless: no symbol period.  Its 100-chip overlay
            # is the long code the overlay search locks.
            CodeComponent(
                name="B2aP", sequence=code_p, branch=Branch.Q,
                overlay=bds_b2a.generate_pilot_secondary_code(prn),
            ),
        ]


class GalE5a(Signal):
    """
    Galileo E5a, processed on its own as a QPSK signal (Galileo OS SIS ICD 2.3.1.2): a data
    component E5a-I (F/NAV) on I and a dataless pilot E5a-Q on Q, both BPSK(10) at 10.23 Mcps
    with equal power.  It is on the carrier of GPS L5 and BeiDou B2a.

    Each component has a secondary code that advances one chip per 1 ms primary period.  The
    data code CS20_1 (20 chips, the same for every satellite) lasts 20 ms, which is exactly one
    F/NAV symbol, so the symbol edge is known once the pilot's 100-chip overlay (CS100_n, one
    for each satellite) is locked.  E5a-QP is not part of this signal (D-067).
    """

    signal_type_id = "GAL_E5A"
    link = LINKS[LinkId.L5]
    carrier_freq_hz = gal_e5a.CARRIER_FREQ_HZ
    tracking_code_rate_chips_per_sec = gal_e5a.CODE_RATE_CHIPS_PER_SEC
    primary_period_ms = gal_e5a.PRIMARY_PERIOD_MS
    sat_id_prefix = "E"
    # SVID 1 to 36 are assigned (ICD 3.6).  Codes exist up to 50; ask for them with `prns=`.
    default_prns = tuple(range(gal_e5a.FIRST_PRN, gal_e5a.LAST_ASSIGNED_PRN + 1))

    @staticmethod
    def _build_components(prn: int) -> list[CodeComponent]:
        # The cached codes are read-only; the component gets its own copy.
        return [
            CodeComponent(
                name="E5aI", sequence=gal_e5a.generate_data_code(prn).copy(), branch=Branch.I,
                overlay=gal_e5a.data_secondary_code().copy(),
                symbol_period_ms=gal_e5a.DATA_SYMBOL_PERIOD_MS,
            ),
            # The pilot is dataless: no symbol period.  Its 100-chip overlay is the long code
            # that the overlay search locks.
            CodeComponent(
                name="E5aQ", sequence=gal_e5a.generate_pilot_code(prn).copy(), branch=Branch.Q,
                overlay=gal_e5a.generate_pilot_secondary_code(prn).copy(),
            ),
        ]


class GalE1(Signal):
    """
    Galileo E1 open service, narrow-band model by default (D-125, ported from Frances
    Bailey's Gal-E1 work).  Data E1-B and pilot E1-C share one carrier phase with equal
    power, both at 1.023 Mcps with a 4092-chip, 4 ms primary code (ICD Eq. 12, Table 10).

    Component order is fixed, because the policies and `utils.nav.symbols` key on it:
    0 = E1-B (I/NAV data, one 4 ms symbol per primary period), 1 = E1-C (the pilot, with
    the 25-chip CS25 overlay, so 100 ms in all).  The data is ready for I/NAV decoding.

    Modulation is CBOC: alpha * BOC(1,1) +/- beta * BOC(6,1), sine phase.  The narrow-band
    model keeps only the BOC(1,1) part (10/11 of the power), as B1C does (D-062): HERON
    collects are too narrow for BOC(6,1).  A BPSK replica would be wrong here: against
    sine BOC(1,1) it has a null at zero lag and peaks half a chip off.  With
    `SignalOptions(boc61=True)` the BOC(6,1) parts join as components 2 (E1B61) and
    3 (E1C61).  Correlation is linear, so CBOC = the weighted sum of these correlations,
    and the int8 correlator needs no CBOC kind (D-125 c).

    Sign: E1-C enters the composite signal with a minus sign (ICD Eq. 12).  The E1-C
    replica carries that sign, so the replica matches what the satellite sends, and E1-B
    symbols come out with the ICD sign when the carrier locks on E1-C.  Acquisition does
    not see the sign.  SVID 1 to 36 are assigned (ICD 3.6).  Codes exist up to 50.
    """

    signal_type_id = "GAL_E1"
    link = LINKS[LinkId.L1]
    carrier_freq_hz = gal_e1.CARRIER_FREQ_HZ
    tracking_code_rate_chips_per_sec = gal_e1.CODE_RATE_CHIPS_PER_SEC
    primary_period_ms = gal_e1.PRIMARY_PERIOD_MS
    sat_id_prefix = "E"
    default_prns = tuple(range(gal_e1.FIRST_PRN, gal_e1.LAST_ASSIGNED_PRN + 1))
    supports_boc61 = True
    default_boc61 = False

    @classmethod
    def _build_components(cls, prn: int) -> list[CodeComponent]:
        # The cached codes are read-only; each component gets its own copy.
        code_b = gal_e1.generate_data_code(prn).copy()
        code_c = gal_e1.generate_pilot_code(prn).copy()
        overlay_c = gal_e1.pilot_secondary_code().copy()
        boc11 = Subcarrier(kind=SubcarrierKind.BOC_SIN, rate_hz=gal_e1.BOC11_SUBCARRIER_RATE_HZ)
        boc61 = Subcarrier(kind=SubcarrierKind.BOC_SIN, rate_hz=gal_e1.BOC61_SUBCARRIER_RATE_HZ)
        # Each component has half of the power; inside it, alpha^2 = 10/11 is BOC(1,1)
        # and beta^2 = 1/11 is BOC(6,1).
        half_boc11 = 0.5 * gal_e1.CBOC_ALPHA**2
        half_boc61 = 0.5 * gal_e1.CBOC_BETA**2
        pilot_sign = gal_e1.E1C_COMPOSITE_SIGN
        components = [
            CodeComponent(
                name="E1B", sequence=code_b, branch=Branch.I, power_weight=half_boc11,
                symbol_period_ms=gal_e1.DATA_SYMBOL_PERIOD_MS, subcarrier=boc11,
            ),
            CodeComponent(
                name="E1C", sequence=(pilot_sign * code_c).astype(np.int8), branch=Branch.I,
                overlay=overlay_c, power_weight=half_boc11, subcarrier=boc11,
            ),
        ]
        if cls.boc61_enabled:
            # Eq. 12: the BOC(6,1) term of E1-B has sign +1 (CBOC(+)).  The E1-C term has
            # the CBOC(-) sign times the composite minus sign: (-1) * (-1) = +1.
            # Wide band only: BOC(6,1) needs more than about 14 Msps.
            components += [
                CodeComponent(
                    name="E1B61", sequence=(gal_e1.E1B_BOC61_SIGN * code_b).astype(np.int8),
                    branch=Branch.I, power_weight=half_boc61,
                    symbol_period_ms=gal_e1.DATA_SYMBOL_PERIOD_MS, subcarrier=boc61,
                ),
                CodeComponent(
                    name="E1C61",
                    sequence=(pilot_sign * gal_e1.E1C_BOC61_SIGN * code_c).astype(np.int8),
                    branch=Branch.I, overlay=overlay_c, power_weight=half_boc61,
                    subcarrier=boc61,
                ),
            ]
        return components


class BdsB1C(Signal):
    """
    BeiDou B1C (open service), narrow-band model: a data component on I and
    the BOC(1,1) part of the pilot on Q, both at 1.023 Mcps (ICD Table 4-2).

    Unlike GPS L1C the two components are in carrier quadrature (data 0
    degrees, pilot 90 degrees), so the pilot carrier loop sees the data on
    its imaginary axis, as on L5 and B2a.  The data has no secondary code.
    The pilot carries a 1800-chip overlay, one chip per 10 ms primary period,
    so it repeats every 18 s; the overlay search is FFT-based, as for L1C.

    The BOC(6,1) part of the pilot (1/11 of the power, in phase with the
    data) is not modelled (D-062).  The sample rate must be at least about
    4 Msps for the BOC(1,1) lobes.  MEO and IGSO satellites send B1C (PRN 1
    to 63).
    """

    signal_type_id = "BDS_B1C"
    link = LINKS[LinkId.L1]
    carrier_freq_hz = bds_b1c.CARRIER_FREQ_HZ
    tracking_code_rate_chips_per_sec = bds_b1c.CODE_RATE_CHIPS_PER_SEC
    primary_period_ms = bds_b1c.PRIMARY_PERIOD_MS
    sat_id_prefix = "C"
    default_prns = tuple(range(bds_b1c.FIRST_PRN, bds_b1c.LAST_PRN + 1))
    # Narrow band by default (D-062).  `with_options(SignalOptions(boc61=True))`
    # adds the BOC(6,1) part as a third component, `B1CP61` (D-077).
    supports_boc61 = True
    default_boc61 = False

    @classmethod
    def _build_components(cls, prn: int) -> list[CodeComponent]:
        # The cached codes are read-only; the component gets its own copy.
        code_d = bds_b1c.generate_data_code(prn).copy()
        code_p = bds_b1c.generate_pilot_code(prn).copy()
        overlay_p = bds_b1c.generate_pilot_secondary_code(prn).copy()
        # ICD 4.2.2: sign(sin(2 pi f t)), the first half-chip positive.  This
        # is `BOC_SIN`.  The subcarrier is evaluated by the correlator; it is
        # not part of the code array (see `code_components`).
        subcarrier = Subcarrier(
            kind=SubcarrierKind.BOC_SIN, rate_hz=bds_b1c.BOC11_SUBCARRIER_RATE_HZ
        )
        components = [
            CodeComponent(
                name="B1CD", sequence=code_d, branch=Branch.I,
                power_weight=bds_b1c.DATA_POWER_FRACTION,
                # One B-CNAV1 symbol is one 10 ms primary period.
                symbol_period_ms=bds_b1c.DATA_SYMBOL_PERIOD_MS,
                subcarrier=subcarrier,
            ),
            # The pilot is dataless: no symbol period.  Its 1800-chip overlay
            # is the long code the overlay search locks.
            CodeComponent(
                name="B1CP", sequence=code_p, branch=Branch.Q, overlay=overlay_p,
                power_weight=bds_b1c.PILOT_BOC11_POWER_FRACTION,
                subcarrier=subcarrier,
            ),
        ]
        if cls.boc61_enabled:
            # QMBOC: the BOC(6,1) part uses the pilot code and overlay, and is in
            # quadrature with the BOC(1,1) part -- so it lies on the I branch,
            # with the data (ICD Table 4-2).  Wide band only: it needs a sample
            # rate far above the 4 Msps that BOC(1,1) needs.
            components.append(
                CodeComponent(
                    name="B1CP61", sequence=code_p, branch=Branch.I, overlay=overlay_p,
                    power_weight=bds_b1c.PILOT_BOC61_POWER_FRACTION,
                    subcarrier=Subcarrier(
                        kind=SubcarrierKind.BOC_SIN,
                        rate_hz=bds_b1c.BOC61_SUBCARRIER_RATE_HZ,
                    ),
                )
            )
        return components


class GpsL1C(Signal):
    """
    GPS L1C: a data component and a pilot, co-located on every chip at 1.023 Mcps
    and -- unlike L5's I/Q -- in the SAME carrier phase (IS-GPS-800J 3.2.1.6.1).
    They are separated by their codes and by a 25/75 power split, nothing else.

    Both carry a subcarrier, which is what makes L1C the first signal here needing
    more than the BPSK correlator: L1CD is BOC(1,1) throughout, and L1CP is
    TMBOC(6,1,4/33) -- BOC(6,1) on 4 of every 33 chips, BOC(1,1) on the rest.

    The pilot carries the 1800-bit L1CO overlay, one bit per 10 ms code period, so
    it repeats only every 18 s.  That is 90 times L5's NH20 and is why the overlay
    search is FFT-based here and runs on a window far shorter than one period.
    """

    signal_type_id = "GPS_L1C"
    link = LINKS[LinkId.L1]
    carrier_freq_hz = gps_l1c.CARRIER_FREQ
    tracking_code_rate_chips_per_sec = gps_l1c.CODE_RATE
    # 10230 chips at 1.023 Mcps.  The first signal here whose primary period is
    # longer than one correlation interval while also carrying an overlay -- see
    # `TrackingChannel._intervals_per_primary_period`.
    primary_period_ms = gps_l1c.PRIMARY_PERIOD_MS
    # Full TMBOC by default, as already written.  `boc61=False` models the pilot
    # as BOC(1,1) on every chip (narrow band, D-077).
    supports_boc61 = True
    default_boc61 = True
    boc61_enabled = True

    @classmethod
    def _build_components(cls, prn: int) -> list[CodeComponent]:
        code_d = (1 - 2 * gps_l1c.get_GPS_L1CD_code_sequence(prn)).astype(np.int8)
        code_p = (1 - 2 * gps_l1c.get_GPS_L1CP_code_sequence(prn)).astype(np.int8)
        overlay_p = (1 - 2 * gps_l1c.get_GPS_L1CO_overlay_sequence(prn)).astype(np.int8)
        return [
            CodeComponent(
                name="L1CD", sequence=code_d, branch=Branch.I,
                power_weight=gps_l1c.L1CD_POWER_FRACTION,
                # One CNAV-2 symbol is exactly one code period, so a symbol flip
                # never lands inside a code period -- and 10 ms is the ceiling on
                # coherent integration for the whole signal, pilot included, since
                # one epoch serves every component.
                symbol_period_ms=_symbol_period_ms(gps_l1c),
                subcarrier=Subcarrier(
                    kind=SubcarrierKind.BOC_SIN, rate_hz=gps_l1c.BOC_SUBCARRIER_RATE
                ),
            ),
            # The dataless pilot, at three times the data component's power.  Same
            # branch as L1CD, so the carrier loop could be handed between them
            # phase-continuously; it starts on the pilot and stays there.
            CodeComponent(
                name="L1CP", sequence=code_p, branch=Branch.I, overlay=overlay_p,
                power_weight=gps_l1c.L1CP_POWER_FRACTION,
                subcarrier=(
                    Subcarrier(
                        kind=SubcarrierKind.TMBOC,
                        rate_hz=gps_l1c.BOC_SUBCARRIER_RATE,
                        pattern=gps_l1c.TMBOC_PATTERN,
                        pattern_rate_hz=gps_l1c.TMBOC_SUBCARRIER_RATE,
                    )
                    if cls.boc61_enabled
                    else Subcarrier(
                        kind=SubcarrierKind.BOC_SIN, rate_hz=gps_l1c.BOC_SUBCARRIER_RATE
                    )
                ),
            ),
        ]


SIGNALS: dict[str, type[Signal]] = {
    GpsL1CA.signal_type_id: GpsL1CA,
    GpsL2C.signal_type_id: GpsL2C,
    GpsL5.signal_type_id: GpsL5,
    BdsB2a.signal_type_id: BdsB2a,
    BdsB1C.signal_type_id: BdsB1C,
    GalE5a.signal_type_id: GalE5a,
    GalE1.signal_type_id: GalE1,
}
SIGNALS[GpsL1C.signal_type_id] = GpsL1C


# --------------------------------------------------------------------------
# Acquisition and tracking policy -- kept separate from the signal
# definitions above (see TODO_SIGNALS.md and the module docstring).
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AcquisitionPolicy:
    """Which single component a signal is acquired on, and how."""

    component_name: str

    # Fold the component's tiered (overlay) code into the replica rather than
    # letting it break coherence.  That lengthens the replica by the overlay's
    # period, and the recovered code phase then carries the overlay phase for
    # free -- the position within the long code says which overlay chip is in
    # play.  See `acquisition_resolves_overlay_phase`.
    include_overlay: bool = False

    # A component whose period is longer than the acquisition code's, and which
    # acquisition therefore leaves unlocated: the dwell pins the signal only
    # modulo the code it correlated against.  `build_ambiguity_search` turns
    # this into a hypothesis search over the same dwell; None means acquisition
    # locates the whole signal (L1 C/A).
    ambiguous_component: str | None = None


ACQUISITION_POLICIES: dict[str, AcquisitionPolicy] = {
    "GPS_L1CA": AcquisitionPolicy(component_name="L1C/A"),
    # Acquisition locates CM's 20 ms period, which leaves CL -- 75 times longer
    # -- unlocated.  Until the search below runs, the channel generates CL from
    # whatever phase CM supplied, i.e. as though CL were at its code origin,
    # which is right 1 time in 75.
    "GPS_L2C": AcquisitionPolicy(component_name="L2CM", ambiguous_component="L2CL"),
    # Acquire on Q x NH20 -- the pilot, with its overlay folded into the
    # replica.  I x NH10 is half the length and was the obvious choice, but it
    # has a degeneracy: L5I's CNAV symbol period EQUALS NH10's, so the data
    # reduces to a sign on each whole composite period and a dwell whose blocks
    # straddle a symbol boundary can score a neighbouring NH10 index above the
    # true one (measured: 8.31 ms recovered for a true 7.31 ms).  Q carries no
    # data at all, so its composite is exact over the full 20 ms.
    #
    # It costs 4x the search grid -- twice the code phase cells and, because the
    # 20 ms replica halves the Doppler bin, twice the Doppler bins.  It buys:
    #
    #   * the shared overlay counter outright.  A 20 ms code phase pins the
    #     counter mod 20, and NH10's index is that mod 10, so BOTH overlays are
    #     resolved and no hypothesis search is needed at all.
    #   * ~1.5 dB, because no data flip breaks coherence inside a block
    #     (measured on real L5: G14 +16.9 -> +18.7, G01 +12.8 -> +14.5,
    #     G08 +1.9 -> +3.4 dB of margin over threshold).
    "GPS_L5": AcquisitionPolicy(component_name="L5Q", include_overlay=True),
    # Acquire on the pilot: three times the data component's power, and dataless
    # within its own 10 ms period.
    #
    # The overlay is NOT folded in, unlike L5's.  L5's NH20 makes a 20 ms replica;
    # L1CO would make an 18 SECOND one.  So acquisition pins the code phase modulo
    # 10 ms and leaves the overlay phase to the post-lock search -- which is what
    # `utils.secondary_code.fft_search` exists for.
    #
    # Nothing is left ambiguous in the `ambiguous_component` sense: both components
    # are 10230 chips, so locating one locates the other.
}
ACQUISITION_POLICIES["GPS_L1C"] = AcquisitionPolicy(component_name="L1CP")

# B2a: acquire on the pilot (OQ-4: pilot only first; summing data and pilot would
# add about 3 dB and can be added later).  The pilot is dataless, so no symbol
# flip breaks the dwell.
#
# The overlay is NOT folded in.  Its period is 100 ms, so a folded replica would
# be 100 ms long: a 10 Hz Doppler bin and 100 times the search grid.  Like L1C,
# acquisition then pins the code phase only modulo one 1 ms primary period and
# the overlay phase comes from the post-lock search (`utils.secondary_code`).
# Each 1 ms block is still a whole primary period, so the overlay can only flip
# the sign between blocks; it cannot break a block.  Sum blocks non-coherently.
#
# Nothing is left ambiguous in the `ambiguous_component` sense: data and pilot
# are both 10230 chips, so locating one locates the other.
ACQUISITION_POLICIES["BDS_B2A"] = AcquisitionPolicy(component_name="B2aP")

# E5a: acquire on the DATA component E5aI with its overlay CS20 folded in (D-109), as GPS L5
# folds NH20 into Q.  Why not the pilot: E5aQ's overlay CS100 is 100 ms and different for each
# satellite, so it could not be folded in, and the pilot was searched in 1 ms coherent blocks.
# On the 2026-11-16 payload data (15 Msps) that found only the two strongest satellites (about
# 38 dB-Hz); a 300 ms test found five more at their almanac Doppler.  CS20 is 20 chips, the same
# for every satellite, and one pass is exactly one 20 ms F/NAV symbol, so the 20 ms replica
# allows 5 ms coherent blocks (about 7 dB more on each block) at half the component power.
#
# The L5 note above applies here too: the symbol period equals the overlay period, so a block
# that straddles a symbol edge can score a neighbouring CS20 index.  That does not reach
# tracking: the 20 ms replica is shorter than the 100 ms overlay counter, so
# `acquisition_resolves_overlay_phase` is False and the post-lock search still finds the
# overlay phase, as before.  Only the code phase modulo 1 ms and the Doppler are used.
ACQUISITION_POLICIES["GAL_E5A"] = AcquisitionPolicy(component_name="E5aI", include_overlay=True)

# B1C: acquire on the pilot's BOC(1,1) part.  It has 29/44 of the power against
# 1/4 for the data, and it is dataless inside one 10 ms period.  The 1800-chip
# overlay (18 s) is not folded in, as for L1C: acquisition pins the code phase
# modulo 10 ms and the post-lock FFT search finds the overlay phase.  Data and
# pilot are both 10230 chips, so nothing is left ambiguous.
ACQUISITION_POLICIES["BDS_B1C"] = AcquisitionPolicy(component_name="B1CP")

# E1: acquire on the pilot E1-C (as Gal-E1 did).  It is dataless inside one 4 ms period, so
# no symbol flip breaks a block, while E1-B flips every 4 ms.  The CS25 overlay is not folded
# in: that would make a 100 ms replica (10 Hz bins, 25 times the grid).  So acquisition pins
# the code phase modulo 4 ms and the post-lock search finds the CS25 phase.  E1-B and E1-C
# are both 4092 chips, so nothing is left ambiguous.  The replica is the BOC(1,1) part of
# the pilot, so a wide-band variant acquires the same way.
ACQUISITION_POLICIES["GAL_E1"] = AcquisitionPolicy(component_name="E1C")


@dataclass(frozen=True)
class TrackingPolicy:
    """
    Which components drive the tracking loops, and how tiered-code sync and
    ambiguity resolution change that.

    `synced_discriminator_policy` applies once a tiered (overlay) code is
    synchronised and can be wiped off.  How LONG the accumulation then runs for
    is deliberately not stated here: it is the caller's `coherent_duration_ms`,
    clamped to what the signal can carry by `coherent_duration_target_ms`.  A
    per-signal constant used to live here and always equalled that clamp, so it
    could only ever disagree with the caller by ignoring them.

    `resolved_discriminator_policy` applies instead of `discriminator_policy`
    when the long-code ambiguity was resolved, i.e. when a component
    acquisition could not locate is now usable.  Distinct from `synced_*`,
    which is about stripping a tiered code: L2C's CL is not correlatable at all
    until its block is known, whereas L5's Q is always correlatable and only
    becomes *dataless* once NH is wiped off.
    """

    discriminator_policy: tracking_channel.LoopDiscriminatorPolicy
    synced_discriminator_policy: tracking_channel.LoopDiscriminatorPolicy | None = None
    resolved_discriminator_policy: tracking_channel.LoopDiscriminatorPolicy | None = None

    # How the overlay phase is searched for, when acquisition did not supply it.
    # Both defaults suit a short Neuman-Hofman overlay; a long one needs an FFT
    # search and a window stated in prompts rather than whole overlay periods --
    # see `utils.secondary_code`.  Strategy, not structure, so it lives here.
    overlay_search: secondary_code.OverlaySearch | None = None
    overlay_prompts_to_observe: int | None = None


TRACKING_POLICIES: dict[str, TrackingPolicy] = {
    "GPS_L1CA": TrackingPolicy(
        discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
            carrier_component=0, code_components=(0,), costas=True
        ),
    ),
    "GPS_L2C": TrackingPolicy(
        # Fallback, used when the CL block is unknown: CM alone, Costas on.  CL
        # cannot be generated at the right phase, so it would feed noise into
        # both loops.
        discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
            carrier_component=0, code_components=(0,), costas=True
        ),
        # Once the block is resolved, CL is a genuine dataless pilot: the
        # carrier loop moves to it and drops Costas wrapping for the full
        # four-quadrant angle, and the delay discriminator combines both
        # equal-power components non-coherently.  Unlike L5's I/Q, CM and CL are
        # time-multiplexed on one carrier branch (both quadrature to P(Y)), so
        # moving the carrier reference between them is phase-continuous and costs
        # no re-pull -- see `CodeSet.share_branch`.
        resolved_discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
            carrier_component=1, code_components=(0, 1), costas=False
        ),
    ),
    "GPS_L5": TrackingPolicy(
        # Carrier runs on Q, the pilot, from the start. I and Q are in
        # quadrature, so switching the carrier component mid-track (e.g. at
        # overlay sync) would force the PLL to re-pull; starting on Q avoids
        # that. Costas stays True until the overlay is stripped: NH20 flips
        # Q's sign every 1 ms, so the pilot is not yet effectively dataless.
        #
        # The delay discriminator combines I and Q non-coherently. They are
        # equal power, so this is worth ~3 dB and costs nothing: overlay and
        # data flips cancel in the magnitudes.
        discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
            carrier_component=1, code_components=(0, 1), costas=True
        ),
        # Once NH is stripped, Q is genuinely dataless: the phase
        # discriminator can use the full four-quadrant angle instead of
        # wrapping at +/-1/4 cycle, which is where the pilot's ~6 dB comes
        # from.
        #
        # The delay discriminator keeps both components.  Capping the epoch at
        # I's 10 ms CNAV symbol is what makes that possible: I now comes out at
        # full magnitude rather than half-cancelled across two symbols, so
        # combining two equal-power components non-coherently is worth ~3 dB.
        # Data flips do not matter here -- the DLL combines magnitudes.
        #
        # Only the *carrier* loop moves to the pilot alone, which is where the
        # dataless four-quadrant discriminator pays.
        synced_discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
            carrier_component=1, code_components=(0, 1), costas=False
        ),
        # The ceiling here is 10 ms, one CNAV symbol on I, and it is read off the
        # code set rather than written down: see `coherent_duration_limits_ms`.
        # NH20's 20 ms period is the tempting choice and buys another 3 dB on the
        # pilot, but one epoch serves every component: Q is dataless and would take
        # it, while I would span two CNAV symbols and cancel.  10 ms is exactly one
        # symbol on I, exactly half an NH20 period on Q -- and since epochs anchor
        # to multiples of their own length in code phase, they keep tiling NH20
        # evenly.  It also leaves I symbol-synchronous, which is what a CNAV
        # decoder wants.
    ),
}
# B2a follows the L5 recipe, because the ICD gives it the same structure: two
# equal-power BPSK(10) components 90 degrees apart, a 1 ms primary period, a
# secondary code on each, and data on I only.  What differs is only the numbers.
TRACKING_POLICIES["BDS_B2A"] = TrackingPolicy(
    # Carrier on B2aP (component 1), the pilot, from the start.  The pilot is in
    # quadrature with the data, so switching components later would force a
    # re-pull.  Costas stays on until the 100-chip pilot overlay is stripped:
    # until then it flips the pilot's sign every 1 ms.
    #
    # The delay discriminator combines both components non-coherently.  They have
    # equal power (ICD Table 4-2), so this is worth about 3 dB.
    discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1), costas=True
    ),
    # Overlay stripped: the pilot is really dataless, so the carrier loop uses the
    # full four-quadrant angle.
    #
    # The coherent ceiling is read off the code set, not written here (see
    # `coherent_duration_limits_ms`): B2aD's 5 ms symbol sets it, so 5 ms at most
    # on this signal against 10 ms on L5.  The default overlay search is used: 100
    # offsets is cheap for brute force, and the default window of whole overlay
    # periods is 0.4 s of tracking.
    synced_discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1), costas=False
    ),
)

# E5a follows the B2a recipe: two equal-power BPSK(10) components in carrier quadrature, a 1 ms
# primary period, a secondary code on each, data on I only.  Carrier on the pilot (component 1)
# from the start; Costas until the 100-chip pilot overlay is stripped; both components in the
# delay loop.  The coherent ceiling is read off the code set: E5aI's 20 ms symbol sets it.
TRACKING_POLICIES["GAL_E5A"] = TrackingPolicy(
    discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1), costas=True
    ),
    synced_discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1), costas=False
    ),
)


# B1C: pilot carrier, as B2a, because the pilot is in quadrature with the data
# (ICD Table 4-2) and a later switch would need a quarter-cycle re-pull.  The
# delay discriminator uses both components, weighted by `power_weight`
# (data 1/4, pilot 29/44).  Costas stays on while the 1800-chip overlay flips
# the pilot sign every 10 ms.  The coherent ceiling is 10 ms (one data symbol).
# The overlay search is the FFT search of L1C: 1800 offsets is too many for
# brute force, and 200 prompts is 2 s of tracking.
TRACKING_POLICIES["BDS_B1C"] = TrackingPolicy(
    discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1), costas=True
    ),
    synced_discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1), costas=False
    ),
    overlay_search=secondary_code.fft_search,
    overlay_prompts_to_observe=200,
)

# Wide-band B1C (D-077): the BOC(6,1) component joins the delay loop.  The carrier
# stays on the BOC(1,1) pilot.  Whether the narrow BOC(6,1) peak needs a smaller
# early-late spacing is tested in `tests/test_boc61_b1c.py`.
TRACKING_POLICIES["BDS_B1C:wb"] = TrackingPolicy(
    discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1, 2), costas=True
    ),
    synced_discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1, 2), costas=False
    ),
    overlay_search=secondary_code.fft_search,
    overlay_prompts_to_observe=200,
)

# E1 (D-125): carrier on the pilot E1-C (component 1).  E1-B and E1-C are on the same
# carrier phase (as L1C), so the data is not in quadrature.  Costas stays on until the CS25
# overlay is stripped: until then it flips the pilot's sign every 4 ms.  The delay loop
# uses both components (equal power, about 3 dB), as for E5a.  This corrects the Gal-E1
# policy, which put the delay loop on E1-B alone.  CS25 has only 25 offsets, so the default
# brute-force overlay search is used; its window of whole periods is 0.4 s.  The coherent
# ceiling is read off the code set: the 4 ms E1-B symbol sets it.
TRACKING_POLICIES["GAL_E1"] = TrackingPolicy(
    discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1), costas=True
    ),
    synced_discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1), costas=False
    ),
)
# Wide-band E1: the two BOC(6,1) parts join the delay loop.  The carrier stays on E1-C.
TRACKING_POLICIES["GAL_E1:wb"] = TrackingPolicy(
    discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1, 2, 3), costas=True
    ),
    synced_discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1, 2, 3), costas=False
    ),
)

TRACKING_POLICIES["GPS_L1C"] = TrackingPolicy(
    # Carrier on L1CP, the pilot, from the start -- three times L1CD's power.
    # Unlike L5 there is no quadrature penalty for choosing either, since both
    # components are in the same carrier phase; the pilot is simply stronger
    # and eventually dataless.
    #
    # The delay discriminator combines both, weighted 75/25 by
    # `power_weight` -- the first signal here where that weighting is not
    # uniform, and the reason `_combine_code_magnitude` weights at all.
    #
    # Costas stays on until the overlay is stripped: L1CO flips L1CP's sign
    # every 10 ms, so the pilot is not yet effectively dataless.
    discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1), costas=True
    ),
    # Once L1CO is wiped off, L1CP really is dataless and the phase
    # discriminator can use the full four-quadrant angle.  That is the whole
    # prize here -- about 6 dB.
    synced_discriminator_policy=tracking_channel.LoopDiscriminatorPolicy(
        carrier_component=1, code_components=(0, 1), costas=False
    ),
    # The ceiling here is also 10 ms, and the reason is worth stating because
    # it differs from L5's: the binding limit is L1CD's CNAV-2 symbol, not the
    # overlay.  One epoch serves every component, so integrating past 10 ms
    # would leave the pilot happy and quietly cancel the data component.
    # Stripping L1CO therefore buys a better discriminator, not a longer
    # accumulation.
    # 1800 offsets is where brute force stops being sensible, and four whole
    # periods would be 72 seconds of tracking before the first attempt.  200
    # prompts is 2 s, and at 40 dB-Hz a 10 ms prompt already carries ~20 dB.
    overlay_search=secondary_code.fft_search,
    overlay_prompts_to_observe=200,
)


# --------------------------------------------------------------------------
# What acquisition leaves ambiguous, and how it is resolved.
# --------------------------------------------------------------------------


def policy_for(table: dict, signal_type: type[Signal]):
    """
    The row of a policy table for `signal_type`.

    A variant (see `Signal.with_options`) looks first for its own row, then falls
    back to the row of its type.  So a variant needs a row only when it must differ.
    """
    return table.get(signal_type.policy_key(), table[signal_type.signal_type_id])


@dataclass(frozen=True)
class AmbiguitySearchPlan:
    """
    How to resolve what acquisition left ambiguous, for one signal.

    `code_set` is correlated as transmitted and only `scored_component` is read.
    `hypothesis_stride_chips` is the acquisition code's period on the signal's chip
    clock, so hypothesis h tests "the dwell is h acquisition periods into the long
    code".
    """

    code_set: CodeSet
    scored_component: int
    num_hypotheses: int
    hypothesis_stride_chips: float
    code_rate_chips_per_sec: float
    description: str


def _acquisition_component(signal_type: type[Signal], signal: Signal) -> CodeComponent:
    policy = policy_for(ACQUISITION_POLICIES, signal_type)
    return signal.code_set.components[signal.code_set.index_of(policy.component_name)]


def acquisition_code(signal_type: type[Signal], signal: Signal) -> np.ndarray:
    """The replica sequence acquisition correlates against, on its own chip clock."""
    policy = policy_for(ACQUISITION_POLICIES, signal_type)
    component = _acquisition_component(signal_type, signal)

    sequence = component.sequence
    if not policy.include_overlay:
        return sequence
    if component.overlay is None:
        raise ValueError(
            f"{signal_type.signal_type_id}: acquisition policy asks to fold in an "
            f"overlay, but component {policy.component_name!r} has none"
        )
    return _tiered_code(sequence, component.overlay)


def acquisition_code_period_ms(signal_type: type[Signal], signal: Signal) -> float:
    rate = signal_type.tracking_code_rate_chips_per_sec
    return len(acquisition_code(signal_type, signal)) / rate * 1e3


def acquisition_resolves_overlay_phase(
    signal_type: type[Signal], signal: Signal
) -> bool:
    """
    True when acquisition correlates a code spanning a whole overlay period, so
    the recovered code phase already carries the overlay index and no separate
    search is needed.  L5 acquires on Q x NH20, whose period is the counter's
    modulus, so it pins both NH20 and -- since the counters share a clock --
    NH10 as well.
    """
    period = signal.overlay_period_ms
    return period > 0 and acquisition_code_period_ms(signal_type, signal) >= period


def handover_code_phase_ms(signal_type: type[Signal], signal: Signal, acquired_ms: float) -> float:
    """
    The acquired code phase that tracking starts from.

    Unchanged, except when acquisition folds an overlay into its replica but the
    replica is shorter than the overlay counter (`acquisition_resolves_overlay_phase`
    is False): then the phase is reduced modulo one primary period.  Why: the
    whole periods of such a phase name an overlay index that tracking does not
    use (it finds the overlay phase itself after lock), and on a signal whose
    symbol equals the folded overlay (E5aI x CS20, D-109) a data flip can make
    that index wrong.  Tracking also places its long epochs from the code phase,
    so a wrong index would put them off the symbol edge.  Modulo one period, the
    hand-over is the same as for a pilot acquired without its overlay.
    """
    if not _acquired_overlay_index_untrusted(signal_type, signal):
        return acquired_ms
    return acquired_ms % signal_type.primary_period_ms


def reacquisition_ambiguity_ms(signal_type: type[Signal], signal: Signal, acquired_ambiguity_ms: float) -> float:
    """
    The code phase ambiguity a re-acquisition may use to measure a tracking gap.

    `tracking_supervisor.ChannelSupervisor.try_reacquire` wraps (re-acquired - predicted)
    code phase into +/- half of this, and adds the result to the prediction.  For a
    signal whose acquired overlay index is not trusted (`handover_code_phase_ms`), only
    the code phase modulo one primary period is real, so the ambiguity is one primary
    period.  Why (D-110 follow-up): with the 20 ms E5aI x CS20 replica of D-109, a
    loss of lock on E34 (2026-11-16, session 172026) was read as a -2 ms gap, and every
    epoch before it was 600 km off.  Every other signal keeps the acquisition's own value.
    """
    if not _acquired_overlay_index_untrusted(signal_type, signal):
        return acquired_ambiguity_ms
    return float(signal_type.primary_period_ms)


def _acquired_overlay_index_untrusted(signal_type: type[Signal], signal: Signal) -> bool:
    """True when acquisition folds in an overlay that is shorter than the overlay counter."""
    policy = policy_for(ACQUISITION_POLICIES, signal_type)
    return policy.include_overlay and not acquisition_resolves_overlay_phase(signal_type, signal)


def build_ambiguity_search(
    signal_type: type[Signal], signal: Signal
) -> AmbiguitySearchPlan | None:
    """
    The long-code search implied by `AcquisitionPolicy.ambiguous_component`, or
    None when acquisition locates the whole signal.

    The acquisition component plays no part in the search: it gave the code
    phase and Doppler, and the hypothesis stride is a whole acquisition period,
    so it would score identically under every hypothesis.  The search therefore
    correlates the ambiguous component alone, still on its own chips of the
    combined clock -- a partial view of the signal, which is what
    `allow_partial_coverage` is for.
    """
    policy = policy_for(ACQUISITION_POLICIES, signal_type)
    if policy.ambiguous_component is None:
        return None

    code_set = signal.code_set
    acquired = code_set.components[code_set.index_of(policy.component_name)]
    ambiguous = code_set.components[code_set.index_of(policy.ambiguous_component)]

    stride_chips = acquired.code_length
    num_hypotheses, remainder = divmod(ambiguous.code_length, stride_chips)
    if remainder or num_hypotheses < 2:
        raise ValueError(
            f"{signal_type.signal_type_id}: {policy.ambiguous_component!r} spans "
            f"{ambiguous.code_length} chips, which is not a whole multiple "
            f"(>1) of {policy.component_name!r}'s {stride_chips}"
        )

    rate = signal_type.tracking_code_rate_chips_per_sec
    period_sec = ambiguous.code_length / rate
    return AmbiguitySearchPlan(
        code_set=build_code_set([ambiguous], allow_partial_coverage=True),
        scored_component=0,
        num_hypotheses=int(num_hypotheses),
        hypothesis_stride_chips=float(stride_chips),
        code_rate_chips_per_sec=rate,
        description=f"{ambiguous.name} block within the {period_sec:g} s pilot code",
    )


# --------------------------------------------------------------------------
# Runtime: tracking channel adapter, and the module-level helpers that tie a
# signal type's components together with its (separately defined) policies.
# --------------------------------------------------------------------------


@dataclass
class TrackingChannelAdapter:
    """Pairs a tracking channel with the signal that configured it."""

    signal: Signal
    channel: tracking_channel.TrackingChannel

    @property
    def outputs(self) -> tracking_channel.SignalTrackingOutputs:
        return self.channel.outputs

    def process_sample_buffer(self, sample_buffer: sample_streaming.SampleBuffer) -> None:
        self.channel.process_sample_buffer(sample_buffer)

    def set_mode_pll(self) -> None:
        self.channel.loop_state.mode = tracking_channel.TrackingLoopMode.PLL

    def component_index(self, name: str) -> int:
        """Index of a named component, e.g. "L2CM"/"L2CL" for L2C."""
        return self.signal.code_set.index_of(name)

    def get_prompt_component(self, component: int = 0) -> np.ndarray:
        return self.outputs.prompt_corr[self.outputs.valid, component]

    def get_early_component(self, component: int = 0) -> np.ndarray:
        return self.outputs.early_corr[self.outputs.valid, component]

    def get_late_component(self, component: int = 0) -> np.ndarray:
        return self.outputs.late_corr[self.outputs.valid, component]


def build_signals(
    signal_type: type[Signal], prns: Iterable[int] | None = None
) -> dict[str, Signal]:
    """Build one `Signal` per PRN, keyed by its satellite id.

    With no `prns` the signal type's own `default_prns` are used (1-32 for GPS,
    1-63 for BeiDou).
    """
    if prns is None:
        prns = signal_type.default_prns
    signals = (signal_type(prn) for prn in prns)
    return {signal.signal_id: signal for signal in signals}


def build_acquisition_code_params(
    signal_type: type[Signal],
    signals: dict[str, Signal],
) -> dict[str, bpsk_acquisition.AcqSignalCodeParameters]:
    params: dict[str, bpsk_acquisition.AcqSignalCodeParameters] = {}
    for signal_id, signal in signals.items():
        # Already zero-filled on any sibling's chips, so it cannot correlate
        # against that sibling's code -- nothing for acquisition to special-case.
        sequence = acquisition_code(signal_type, signal)
        params[signal_id] = bpsk_acquisition.AcqSignalCodeParameters(
            rate_chips_per_sec=signal_type.tracking_code_rate_chips_per_sec,
            length_chips=len(sequence),
            sequence=sequence,
            carrier_freq_hz=signal_type.carrier_freq_hz,
            # Acquisition evaluates it from the fractional chip position, exactly
            # as the correlator does, so the replica and the tracking channel see
            # one subcarrier on one chip axis.
            subcarrier=_acquisition_component(signal_type, signal).subcarrier,
        )
    return params


def resolve_acquisition_ambiguities(
    signal_type: type[Signal],
    signals: dict[str, Signal],
    acquisition_results: dict[str, bpsk_acquisition.AcquisitionResult],
    sample_block: np.ndarray,
    acq_config: bpsk_acquisition.AcquisitionConfiguration,
    signal_ids: Iterable[str] | None = None,
) -> dict[str, ambiguity_resolution.AmbiguityResolution]:
    """
    Run each signal's long-code search over the acquisition dwell.

    The same samples acquisition used are reused, with the same coherent block
    structure, so the hypothesis scores carry exactly the Doppler loss the
    acquisition already survived and no refinement step is needed in between.

    Signals with no ambiguous component (L1 C/A, L5) are skipped, as are ones
    that did not acquire.
    """
    if signal_ids is None:
        signal_ids = [
            sid for sid, result in acquisition_results.items() if result.signal_detected
        ]

    resolutions: dict[str, ambiguity_resolution.AmbiguityResolution] = {}
    for signal_id in signal_ids:
        signal = signals[signal_id]
        plan = build_ambiguity_search(signal_type, signal)
        if plan is None:
            continue
        acq_result = acquisition_results[signal_id]
        resolutions[signal_id] = ambiguity_resolution.resolve_code_ambiguity(
            sample_block,
            acq_config.sample_rate,
            code_set=plan.code_set,
            scored_component=plan.scored_component,
            acquired_code_phase_sec=acq_result.acq_code_phase_seconds,
            doppler_hz=acq_result.acq_doppler_hz,
            carrier_freq_hz=signal_type.carrier_freq_hz,
            nominal_code_rate_chips_per_sec=plan.code_rate_chips_per_sec,
            coherent_length_samples=acq_config.coherent_length_samples,
            num_blocks=acq_config.num_blocks,
            num_hypotheses=plan.num_hypotheses,
            hypothesis_stride_chips=plan.hypothesis_stride_chips,
        )
    return resolutions


def requires_bit_sync(signal_type: type[Signal], signal: Signal) -> bool:
    """
    Whether the data symbol boundary has to be found statistically.

    True for GPS L1 C/A alone, and for the reason `utils.nav.bitsync` describes:
    every other signal here hands the boundary over for free, either through an
    overlay whose phase is synchronised or through a primary code period that is
    itself one symbol long.  L1 C/A has a 1 ms code under a 20 ms bit and nothing
    tying the two together, so the twenty candidate boundaries are
    indistinguishable until the data itself picks one out.
    """
    if signal.overlay_period_ms:
        return False
    symbol_periods = [
        c.symbol_period_ms
        for c in signal.code_set.components
        if c.symbol_period_ms is not None
    ]
    return bool(symbol_periods) and min(symbol_periods) > signal_type.primary_period_ms


def tracking_signal_params(
    signal_type: type[Signal], signal: Signal
) -> tracking_channel.TrackingSignalParameters:
    """The signal's structure as the tracking channel wants it."""
    return tracking_channel.TrackingSignalParameters(
        code_set=signal.code_set,
        nominal_code_rate_chips_per_sec=signal_type.tracking_code_rate_chips_per_sec,
        carrier_freq_hz=signal_type.carrier_freq_hz,
        primary_period_ms=signal_type.primary_period_ms,
    )


def coherent_duration_target_ms(
    signal_type: type[Signal],
    signal: Signal,
    requested_ms: int,
    warn: bool = True,
) -> int:
    """
    How long the coherent accumulation runs once the channel is synchronised.

    The caller's `coherent_duration_ms` is a CAP, not a target: this returns it
    unchanged when the signal can carry it and cuts it down when it cannot.  Two
    ways it gets cut, and a warning either way, because the loop the caller ends
    up with is not the one they configured:

      too long      past the shortest data symbol the signal carries -- 10 ms on
                    L5 and L1C, 20 ms on L1 C/A and L2C.  Beyond that the epoch
                    spans a symbol boundary and the data components cancel.
      not a divisor rounded DOWN to one.  Epochs anchor to multiples of their
                    own length, so 3 ms against L5's 10 ms symbol would put every
                    third epoch across a boundary; 2 ms tiles it exactly.

    The overlay is taken as stripped, which is what makes this the SYNCED length
    rather than the starting one.  Every signal here starts at one correlation
    interval regardless (see `create_tracking_channels`), so the un-stripped
    bound never binds anything.
    """
    signal_params = tracking_signal_params(signal_type, signal)
    target_ms = tracking_channel.clamp_coherent_duration_ms(
        signal_params, requested_ms, overlay_stripped=True
    )
    if warn and target_ms != requested_ms:
        limits = tracking_channel.coherent_duration_limits_ms(
            signal_params, overlay_stripped=True
        )
        limit_ms, reason = min(limits)
        warnings.warn(
            f"{signal_type.signal_type_id}: coherent_duration_ms {requested_ms} is not "
            f"usable on this signal, which is bounded by {reason} at {limit_ms} ms and "
            f"can only use lengths that divide it; coherent integration is capped at "
            f"{target_ms} ms.",
            RuntimeWarning,
            stacklevel=3,
        )
    return target_ms


def create_tracking_channels(
    signal_type: type[Signal],
    signals: dict[str, Signal],
    acquisition_results: dict[str, bpsk_acquisition.AcquisitionResult],
    tracking_signal_ids: Iterable[str],
    loop_params: tracking_channel.TrackingLoopParameters,
    output_capacity: int,
    start_mode_pll: bool = False,
    ambiguity_resolutions: dict[str, ambiguity_resolution.AmbiguityResolution]
    | None = None,
    cn0_params: tracking_channel.CN0EstimatorParameters | None = None,
    code_phase_ms_overrides: dict[str, float] | None = None,
) -> dict[str, TrackingChannelAdapter]:
    tracking_policy = policy_for(TRACKING_POLICIES, signal_type)

    # EVERY signal starts at one correlation interval and extends afterwards.  The
    # requested duration is therefore the duration to extend TO, never the one the
    # channel opens with.  Two independent reasons, and it is worth separating them
    # because only the first is about knowing where a symbol begins:
    #
    #   Doppler.  Acquisition leaves a residual of up to half a search bin, and a
    #     coherent accumulation of length T loses sinc(df*T) to it.  Worse, the FLL
    #     discriminator wraps at `half_range / T` -- +/-250 Hz at 1 ms with Costas,
    #     +/-25 Hz at 10 ms -- so a channel opened long can start with its residual
    #     OUTSIDE the range of the loop meant to remove it, and the FLL then pulls
    #     the wrong way.  One millisecond is where the pull-in range is widest and
    #     the Doppler loss is negligible, which is exactly what a loop that has not
    #     converged yet needs.  This applies to every signal.
    #   Boundary.  A signal whose symbol boundary is not known yet ALSO cannot open
    #     a multi-interval grid: there is nothing to anchor it to, and anchoring on
    #     the code phase lattice instead misplaces every epoch by the offset between
    #     the two (see `TrackingChannel._observe_bit_sync`).  One interval is the
    #     only length at which that offset is measurable at all.  L1 C/A alone.
    #
    # The extension back to the requested length is gated on PLL lock and on a real
    # symbol boundary, in `TrackingChannel._maybe_extend_coherent_duration`.
    interval_ms = tracking_channel.CORRELATION_INTERVAL_MS
    # Any PRN answers this -- overlay presence and symbol periods are properties of
    # the signal, not of the satellite -- and `tracking_signal_ids` is only an
    # Iterable, so peeking into it here would consume a caller's generator.
    probe = next(iter(signals.values()), None)
    synced_coherent_duration_ms = loop_params.coherent_duration_ms
    if probe is not None:
        # Warned once per signal type, not once per satellite: the bound comes from
        # the code set, so every PRN would report the same cap.
        synced_coherent_duration_ms = coherent_duration_target_ms(
            signal_type, probe, loop_params.coherent_duration_ms
        )
    start_loop_params = replace(loop_params, coherent_duration_ms=interval_ms)
    # Capacity is one row per epoch, and the epochs before the extension are the
    # short ones.  A channel that never reaches PLL -- or whose bit sync never
    # converges -- stays short for the whole run, so the honest bound is the run
    # length in intervals; anything less truncates the record silently, exactly
    # where a reader would be looking to find out why it never extended.
    output_capacity = output_capacity * (synced_coherent_duration_ms // interval_ms)

    channels: dict[str, TrackingChannelAdapter] = {}
    for signal_id in tracking_signal_ids:
        signal = signals[signal_id]
        acq_result = acquisition_results[signal_id]

        # The resolved offset is simply part of the code phase: it says how far into
        # the long code the signal actually is, which acquisition could only pin down
        # modulo the code it correlated against.  L2C needs it or CL is generated as
        # though at its code origin, right 1 time in 75.
        #
        # An unresolved (low-confidence) search is ignored rather than trusted,
        # leaving the pre-existing behaviour.
        code_phase_offset_ms = 0.0
        resolution_applied = False
        resolution = (ambiguity_resolutions or {}).get(signal_id)
        plan = build_ambiguity_search(signal_type, signal)
        if resolution is not None and resolution.resolved and plan is not None:
            resolution_applied = True
            code_phase_offset_ms = (
                resolution.offset_chips / plan.code_rate_chips_per_sec * 1e3
            )
        elif resolution is not None and plan is not None:
            # The search ran and could not decide.  Guessing would be worse than
            # waiting: a mis-phased wipe-off never locks at all once the pilot
            # discriminator drops Costas wrapping.  Say so, because the visible
            # consequence is that the configured integration does not take effect.
            warnings.warn(
                f"{signal_id}: {plan.description} unresolved "
                f"(confidence {resolution.confidence:.2f} < threshold); tracking starts at "
                f"{interval_ms} ms and the configured {synced_coherent_duration_ms} ms "
                f"coherent integration is NOT active yet. The channel falls back to "
                f"searching for the overlay phase after PLL lock, and will extend only if "
                f"that succeeds.",
                RuntimeWarning,
                stacklevel=2,
            )

        # `acq_result.acq_code_phase_seconds` is wrapped into one period of the
        # acquisition code (1 ms for L1 C/A, 20 ms for L5/L2C CNAV) -- acquisition
        # has no way to see how many whole periods have cumulatively elapsed, only
        # phase within one. `code_phase_ms` downstream is the opposite: an
        # ever-growing, UNWRAPPED counter (`TrackingSignalState.propagate_phase`
        # never wraps it), and `TimeAnchor.transmit_time_s` reconstructs satellite
        # time as a pure linear function of it. Seeding straight from the wrapped
        # acquisition result is correct for the very first acquisition, where
        # uptime is near zero and wrapped-vs-cumulative coincide -- but wrong for
        # a re-acquisition, where it silently discards however many whole code
        # periods elapsed before the gap. `code_phase_ms_overrides` lets a caller
        # that already knows the correctly unwrapped phase (see
        # `ChannelSupervisor.try_reacquire`, which computes it as
        # `predicted_code_phase_ms(...) + implied_gap_ms`) supply it directly,
        # instead of the wrapped value being used as if it were cumulative.
        override_code_phase_ms = (code_phase_ms_overrides or {}).get(signal_id)
        base_code_phase_ms = (
            handover_code_phase_ms(signal_type, signal, acq_result.acq_code_phase_seconds * 1e3)
            if override_code_phase_ms is None
            else override_code_phase_ms
        )

        code_rate_ms_per_sec = (
            1.0 + acq_result.acq_doppler_hz / signal_type.carrier_freq_hz
        ) * 1e3
        initial_state = tracking_channel.TrackingSignalState(
            uptime_epoch_ms=acq_result.uptime_epoch_ms,
            code_phase_ms=base_code_phase_ms + code_phase_offset_ms,
            code_rate_ms_per_sec=code_rate_ms_per_sec,
            carrier_phase_cycles=0.0,
            carrier_rate_cyc_per_sec=acq_result.acq_doppler_hz,
        )
        signal_params = tracking_signal_params(signal_type, signal)
        # A signal with a tiered code can start already synced: the acquisition
        # code phase is in the overlay's frame, so the overlay index of the first
        # correlation interval is just its integer millisecond.  That skips the
        # post-lock search entirely -- wipe-off and the pilot discriminator are
        # live from the first interval, while the coherent accumulation still
        # waits for PLL lock (see TrackingChannel).
        initial_overlay_counter = None
        if acquisition_resolves_overlay_phase(signal_type, signal):
            # The first correlation interval starts at ceil(code phase); the
            # overlay counter counts PRIMARY CODE PERIODS, so that millisecond is
            # divided by the period rather than used directly.  The two are the
            # same number on L5 and only on L5.
            primary_period_ms = signal_type.primary_period_ms
            initial_overlay_counter = int(
                np.ceil(initial_state.code_phase_ms) // primary_period_ms
            ) % (signal.overlay_period_ms // primary_period_ms)

        # A resolved ambiguity makes a component usable that was not before, so it
        # can change which components drive the loops -- for L2C that is the whole
        # point, moving the carrier onto the CL pilot.
        discriminator_policy = tracking_policy.discriminator_policy
        if resolution_applied and tracking_policy.resolved_discriminator_policy is not None:
            discriminator_policy = tracking_policy.resolved_discriminator_policy

        channel = tracking_channel.TrackingChannel(
            loop_params=start_loop_params,
            signal_params=signal_params,
            initial_signal_state=initial_state,
            output_capacity=output_capacity,
            discriminator_policy=discriminator_policy,
            synced_policy=tracking_policy.synced_discriminator_policy,
            synced_coherent_duration_ms=synced_coherent_duration_ms,
            cn0_params=cn0_params,
            initial_overlay_counter=initial_overlay_counter,
            overlay_search=tracking_policy.overlay_search,
            overlay_prompts_to_observe=tracking_policy.overlay_prompts_to_observe,
        )

        adapter = TrackingChannelAdapter(signal=signal, channel=channel)
        if start_mode_pll:
            adapter.set_mode_pll()
        channels[signal_id] = adapter
    return channels
