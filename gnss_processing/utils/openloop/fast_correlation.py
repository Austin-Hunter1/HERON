"""
A faster correlation kernel for the open-loop correlator (D-114).

Why a second kernel: the open-loop run correlates every 1 ms block at a few hundred
delay lags.  The shared tracking kernel (`bpsk_correlation.correlate__multicomponent`)
loops sample -> lag -> component and, at each of those steps, computes a `floor`, an
integer modulo and a branch on the code symbol.  With 15,000 samples, 372 lags and two
components that is 11 million slow steps per block, and it took about 99 % of the
notebook 03 run time (2026-11-17 timing of collect 20261116_172026).

This kernel gives the same sums with less work in the inner loop:

1. It removes the carrier from the block ONCE (one complex rotation per sample),
   not once for each lag.
2. It finds the chip of each sample once for each FRACTIONAL lag class.  Two lags
   whose phases differ by a whole number of chips put every sample on chips that
   differ by that same whole number; with a 0.1-chip lag step there are only ten
   classes.  Lag j then reads the code at (its whole-chip offset + the shared chip
   index of the sample).
3. It reads the code from a copy that is unrolled over the lag window, so the inner
   loop has no modulo and no branch.  numba can then vectorise it (`fastmath`).

The chip that each sample uses is the same as in the reference kernel:
floor(code phase + bin offset + n * chips_per_sample).  The two kernels differ only in
float rounding (this kernel keeps the carrier and the sums in float64; the reference
kernel rotates the carrier in complex64), so the outputs agree to about 1e-5 of the
peak.  `tests/test_openloop_fast_kernel.py` checks this for GPS L5, Galileo E5a and
BeiDou B2a.

Signals with a subcarrier (BOC, for example B1C) are not supported here; the caller
must use the reference kernel for them (config `openloop.kernel = reference`).
"""

from __future__ import annotations

import numba as nb
import numpy as np

# Fractional lag phases closer than this (in chips) share one chip-index row.  The
# phases of one class differ only by float rounding (about 1e-12 chip).
_CLASS_RESOLUTION_CHIPS = 1e-9


@nb.njit(nogil=True, cache=True)
def _wipe_carrier(samples, phase0_cycles, freq_cycles_per_sample, out_re, out_im):
    """samples * exp(-j 2 pi (phase0 + f n)), in float64, into out_re / out_im."""
    c = np.cos(-2.0 * np.pi * phase0_cycles)
    s = np.sin(-2.0 * np.pi * phase0_cycles)
    rc = np.cos(-2.0 * np.pi * freq_cycles_per_sample)
    rs = np.sin(-2.0 * np.pi * freq_cycles_per_sample)
    for n in range(len(samples)):
        x = samples[n]
        xr = float(x.real)
        xi = float(x.imag)
        out_re[n] = xr * c - xi * s
        out_im[n] = xr * s + xi * c
        # Rotate the local carrier by one sample.  Renormalise every 1024 samples
        # so the float64 recurrence keeps unit amplitude over long blocks.
        c, s = c * rc - s * rs, c * rs + s * rc
        if (n & 1023) == 1023:
            g = 1.0 / np.sqrt(c * c + s * s)
            c *= g
            s *= g


@nb.njit(nogil=True, fastmath=True, cache=True)
def _correlate_shared(x_re, x_im, code_ext, lag_offsets, lag_class, chip_index, out):
    """
    out[j, c] += sum_n x[n] * code_ext[c, lag_offsets[j] + chip_index[lag_class[j], n]].

    `fastmath` lets numba reorder the two sums so it can vectorise them; the order
    changes the result only at the float64 rounding level.
    """
    num_samples = len(x_re)
    for j in range(len(lag_offsets)):
        offset = lag_offsets[j]
        row = chip_index[lag_class[j]]
        for c in range(code_ext.shape[0]):
            code = code_ext[c]
            acc_re = 0.0
            acc_im = 0.0
            for n in range(num_samples):
                v = code[offset + row[n]]
                acc_re += v * x_re[n]
                acc_im += v * x_im[n]
            out[j, c] += np.complex64(acc_re + 1j * acc_im)


def correlate_lag_outer(
    samples: np.ndarray,
    samp_rate: float,
    initial_carr_phase_cycles: float,
    doppler_freq_hz: float,
    code_set,
    code_rate_chips_per_sec: float,
    initial_code_phase_chips: float,
    bin_offsets_chips: np.ndarray,
    output: np.ndarray,
) -> None:
    """
    Correlate `samples` against every component of `code_set` at every bin.

    The arguments and the in-place accumulation into `output` (num_bins,
    num_components) are the same as for `bpsk_correlation.correlate__multicomponent`,
    so the open-loop correlator can call either kernel.
    """
    if code_set.has_subcarrier:
        raise ValueError("correlate_lag_outer: signals with a subcarrier need the reference kernel "
                         "(set openloop.kernel = reference)")
    samples = np.ascontiguousarray(samples, dtype=np.complex64)
    n = len(samples)
    x_re = np.empty(n, dtype=np.float64)
    x_im = np.empty(n, dtype=np.float64)
    _wipe_carrier(samples, float(initial_carr_phase_cycles),
                  float(doppler_freq_hz) / float(samp_rate), x_re, x_im)

    # Each lag: a whole-chip start K and a fractional phase.  Lags with the same
    # fractional phase (a class) share the chip index of every sample.
    chips_per_sample = float(code_rate_chips_per_sec) / float(samp_rate)
    phase = (float(code_set.wrap_code_phase_chips(initial_code_phase_chips))
             + np.asarray(bin_offsets_chips, dtype=np.float64))
    whole = np.floor(phase).astype(np.int64)
    frac = phase - whole
    _, lag_class = np.unique(np.round(frac / _CLASS_RESOLUTION_CHIPS).astype(np.int64),
                             return_inverse=True)
    lag_class = lag_class.astype(np.int64).ravel()
    first_of_class = np.array([np.flatnonzero(lag_class == q)[0]
                               for q in range(lag_class.max() + 1)])
    sample_chips = np.arange(n, dtype=np.float64) * chips_per_sample
    chip_index = np.floor(frac[first_of_class, None] + sample_chips[None, :]).astype(np.int64)

    # The code of each component, unrolled from the earliest chip any lag reads to
    # the latest, so no read wraps.
    k_min = int(whole.min())
    span = int(whole.max() - k_min + chip_index.max() + 2)
    chips = k_min + np.arange(span, dtype=np.int64)
    code_ext = np.empty((code_set.num_components, span), dtype=np.float64)
    for c in range(code_set.num_components):
        start = int(code_set.component_code_start_indices[c])
        length = int(code_set.component_code_lengths[c])
        code_ext[c] = code_set.codes_flat[start + np.mod(chips, length)]

    _correlate_shared(x_re, x_im, code_ext, whole - k_min, lag_class, chip_index, output)
