"""
Galileo E5a: which 5 ms epoch opens a 20 ms F/NAV symbol is read from the data (D-110).

On the 2026-11-16 payload data the E5a channels ran 5 ms epochs under a 20 ms symbol. The
channel put its epochs on the true symbol edge (from the CS20 overlay counter), but the
saved code phase counts from the acquisition origin, so the code-phase rule in
`symbols.extract` picked the wrong epoch on most satellites: 5 ms off gave pseudoranges
1500 km wrong, 10 ms off gave no page at all. These tests build that situation with known
symbols: the old rule must fail on it, and the data rule must recover the true symbols.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from utils.nav import symbols

EPOCH_MS = 5.0
SYMBOL_MS = 20.0
EPS = int(SYMBOL_MS // EPOCH_MS)
AMPLITUDE = 1000.0


def _outputs(truth, first_symbol_epoch, code_phase_start_ms, n_epochs=800, noise=150.0, seed=7):
    """
    Locked, overlay-synced 5 ms epochs of the E5a data component (component 0).

    `first_symbol_epoch` is the index (0-3) of the first epoch that opens a symbol.
    `code_phase_start_ms` is the code phase logged for epoch 0, which the old rule trusted.
    The data is on the imaginary axis (in quadrature with the pilot carrier reference).
    """
    rng = np.random.default_rng(seed)
    symbol_of_epoch = (np.arange(n_epochs) + (EPS - first_symbol_epoch) % EPS) // EPS
    data = np.asarray(truth, float)[symbol_of_epoch]
    prompt = np.zeros((n_epochs, 2), dtype=complex)
    prompt[:, 0] = rng.normal(0.0, noise, n_epochs) + 1j * (AMPLITUDE * data + rng.normal(0.0, noise, n_epochs))
    prompt[:, 1] = 2.0 * AMPLITUDE + 1j * rng.normal(0.0, noise, n_epochs)
    return SimpleNamespace(
        valid=slice(0, n_epochs),
        pll_mode=np.ones(n_epochs, dtype=bool),
        overlay_synced=np.ones(n_epochs, dtype=bool),
        epoch_duration_ms=np.full(n_epochs, EPOCH_MS),
        prompt_corr=prompt,
        uptime_epoch_ms=np.arange(n_epochs) * EPOCH_MS,
        code_phase_ms=code_phase_start_ms + np.arange(n_epochs) * EPOCH_MS,
        bit_synced=np.zeros(n_epochs, dtype=bool),
        output_index=n_epochs,
    )


def _old_rule_phase(code_phase_start_ms):
    """The code-phase rule of `symbols.extract`, before D-110."""
    offset = code_phase_start_ms % SYMBOL_MS
    return round((SYMBOL_MS - offset) % SYMBOL_MS / EPOCH_MS) % EPS


def _truth(n=220, seed=13):
    return np.where(np.random.default_rng(seed).integers(0, 2, n) == 1, -1.0, 1.0)


def test_e5a_is_switched_to_the_data_rule():
    """D-110: E5a joins B1C; GPS L5 and B2a keep the code-phase rule."""
    assert symbols.SYMBOL_PHASE_FROM_DATA["GAL_E5A"] is True
    assert symbols.SYMBOL_PHASE_FROM_DATA.get("GPS_L5", False) is False
    assert symbols.SYMBOL_PHASE_FROM_DATA.get("BDS_B2A", False) is False


@pytest.mark.parametrize("first_symbol_epoch, code_phase_start_ms", [
    (0, 5.0),    # code phase says 3 epochs in: the real E04/E05/E23 case (5 ms off)
    (0, 10.0),   # 10 ms off: the real E06/E09/E31 case (no page decoded)
    (0, 15.0),   # 5 ms off the other way: the real E34 case
    (2, 0.0),    # the symbol starts mid-way into the stretch
    (1, 15.0),   # both rules agree
])
def test_the_symbols_are_the_true_symbols_whatever_the_code_phase_says(first_symbol_epoch, code_phase_start_ms):
    truth = _truth()
    stream = symbols.extract(_outputs(truth, first_symbol_epoch, code_phase_start_ms), "GAL_E5A")
    assert stream.epochs_per_symbol == EPS
    soft = np.asarray(stream.soft)
    assert len(soft) > 150
    # The first whole symbol is symbol 0 when epoch 0 opens it, else symbol 1.
    first_whole = 0 if first_symbol_epoch == 0 else 1
    assert np.array_equal(np.sign(soft), truth[first_whole:first_whole + len(soft)])
    # No symbol mixes two: every one has the full four-epoch amplitude.
    assert np.abs(soft).min() > 0.6 * EPS * AMPLITUDE
    # The time stamp of each symbol is its first epoch, so a pseudorange is not 5 ms off.
    assert stream.uptime_ms[0] == pytest.approx(first_symbol_epoch * EPOCH_MS)


def test_the_scenario_really_defeats_the_old_rule():
    """Guard: in the real cases the code-phase rule picks the wrong epoch."""
    for start in (5.0, 10.0, 15.0):
        assert _old_rule_phase(start) != 0


def test_four_epochs_per_symbol_is_decided_with_full_contrast():
    """
    D-110: with 4 epochs per symbol a wrong phase holds one true edge among its three
    inside positions, so a whole-phase score sat at the contrast limit and gave None on
    clear flight data.  The per-position score must decide every phase here.
    """
    truth = _truth(n=400, seed=21)
    for first in range(EPS):
        out = _outputs(truth, first, 0.0, n_epochs=1500, noise=400.0, seed=first)
        assert symbols.symbol_phase_from_data(out.prompt_corr[:, 0], EPS, in_quadrature=True) == first
