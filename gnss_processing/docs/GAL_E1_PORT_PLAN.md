# Galileo E1 port plan

Date: 2026-12-02. Branch: `feat/gal-e1`, made from `fix/signal-model-d105` (head a26a78f).
Source: Frances Bailey's repository <https://github.com/francesgbailey/Gal-E1> (head 4eb81dc).

This plan ports Galileo E1 acquisition, tracking and I/NAV navigation into `gnss_processing/`.
D-039 puts Galileo E1 in the signal plan. D-125 records the answers to the questions of section 5.

## 1. What Gal-E1 is

Gal-E1 is not a git fork. It is a set of files that Frances uploaded. They come from upstream
`gps-tracking-example` as it was in about October 2026. Since then, the HERON copy has added
L1C, E5a, B1C, B2a, the BOC(6,1) switch, multi-signal navigation and batch runs. The HERON
`utils/signal_interfaces.py` differs from her file by about 670 lines. Thus a merge or a file copy
would remove HERON work. We port the Galileo parts only, and we write them in the HERON pattern.

| Gal-E1 file | Upstream file | What she changed |
|---|---|---|
| `gal_E1.py` | new (she put it in the `gnss-tools` submodule) | Constants, E1-B and E1-C hex memory codes for PRN 1 to 50, hex-to-chip conversion, CS25 secondary code, CBOC constants |
| `signal_interfaces.py` | `utils/signal_interfaces.py` | `GalileoE1` class, `E1` link, `constellation_prefix`, acquisition and tracking policies |
| `code_components.py` | `utils/code_components.py` | `SubcarrierKind.CBOC` with two weighted rates |
| `bpsk_correlation.py` | `utils/bpsk_correlation.py` | Kernel returns a float CBOC value |
| `symbols.py` | `utils/nav/symbols.py` | `GALILEO_E1` entries (E1-B data, 4 ms) |
| `metadata.yml` | Haleakala example | An `E1` band on the RX7 channel (5 Msps) |
| `00-*.py`, `01-*.py`, `02-*.py` | notebooks | E1 settings (4 ms replica, 0.5 Hz DLL); notebook 02 stops before navigation |

## 2. Findings

1. **The CBOC model is not used.** `GalileoE1._build_components` gives no subcarrier to E1-B or
   E1-C. Thus the receiver correlates E1 as BPSK(1). Sine-phased BOC(1,1) has a correlation null
   at zero lag. At 5 Msps the BOC(1,1) main lobes pass the filter, so the tracker can lock on a
   side peak about 0.5 chip off.
2. **The tracking policy and the README do not agree.** The code has `code_components=(0,)`
   (DLL on E1-B, the data). The README has `(1,)` (E1-C, the pilot).
3. **The kernel change is not necessary.** The HERON correlator keeps int8 subcarriers for speed
   (D-077 measured 37 % for a run-time branch). Correlation is linear, so
   CBOC = alpha * corr(BOC(1,1)) -/+ beta * corr(BOC(6,1)). Wide-band B1C already uses this split
   (component `B1CP61`, D-077). Thus `bpsk_correlation.py` and `code_components.py` stay as they are.
4. **The code module is in the wrong place.** HERON cannot push to `gnss-tools` (D-044, D-048).
   The module goes in `utils/gal_e1.py`. The code tables go in `docs/icd/`, as for E5a.
5. **The names do not agree with HERON.** She uses `GalileoE1`, `"GALILEO_E1"`,
   `constellation_prefix`, a new `E1` link and an `E1` band. HERON uses `GalE5a`, `"GAL_E5A"`,
   `sat_id_prefix`. E1 is on the L1 carrier. The flight config has only `L1` and `L5` bands.
6. **Notebook 02 is a stub for E1.** Her C/N0 diagnostic is useful. The rest of the HERON
   notebook 02 must stay as it is.

What has value: the 100 memory codes (checked against the ICD in P0, section 6), the CS25 code,
the CBOC constants, and the acquisition and tracking settings she tested on the Haleakala data.

## 3. Phases

Each phase ends with `pytest`, `ruff` and the regression goldens at the P0 baseline or better.
Commits carry a `Co-authored-by:` trailer for Frances, because her history cannot come across.

| Phase | Work | Done when |
|---|---|---|
| **P0** | Record the test baseline. Put the E1-B and E1-C codes in `docs/icd/e1_code_tables.json`. Check them against the ICD with `docs/icd/verify_e1_tables.py`. | The tables agree with the ICD for every PRN. |
| **P1** | Add `utils/gal_e1.py`: int8 +1/-1 codes, cached, read from the JSON, with CS25 and the CBOC constants. Add `tests/test_e1_codes.py`. | The code tests pass. |
| **P2** | Add the `GalE1` class on `LinkId.L1`, `sat_id_prefix = "E"`. E1-B (component 0): CBOC(+), 4 ms symbol, ready for I/NAV (D-125 e). E1-C (component 1): CBOC(-), CS25 overlay. Default narrow band: BOC(1,1) only (as B1C, D-062). The `boc61` option adds the BOC(6,1) components. Acquisition on E1-C. Carrier on E1-C; Costas on until the CS25 overlay is synchronized. DLL on E1-B and E1-C (equal power), as E5a. Add the `GAL_E1` rows to `utils/nav/symbols.py` (data component 0, 4 ms symbol, data in phase with the pilot). | A synthetic CBOC signal locks on the true peak, not on a side peak. `symbols.extract()` gives E1-B symbols with the correct sign. |
| **P3** | Notebooks 00 and 01: add E1 to the signal tables with her tested settings. Add `GAL_E1` to `transmitting_prns.yml` and to the observables frequency map. | E1 tracks on the Haleakala example and on one HERON L1 collect, and the E1-B symbols are saved. |
| **P4** | **I/NAV decoding** (`utils/nav/inav.py`), reusing the F/NAV parts of `utils/nav/fnav.py`: sync pattern 0101100000 in both polarities, even and odd page parts of 250 symbols (1 s each), block deinterleaver 30 x 8, the same rate-1/2 K=7 Viterbi decoder, CRC-24Q over the joined page, word types 1 to 5 (ephemeris, clock, ionosphere, BGD, GST), and ephemeris assembly into `utils/nav/ephemeris.py`. Tests with pages built by an encoder, as `test_nav_fnav.py` does. | Words 1 to 5 decode on a real E1 track and the ephemeris agrees with the broadcast RINEX for the same satellite. |
| **P5** | Notebook 02: E1 time anchors from GST in word 5 (or word 0), pseudoranges, and E1 in the single-signal and multi-signal fixes. Keep her E1-C C/N0 diagnostic as a cell. | An E1-only position fix within the limits used for E5a. |

## 4. Files that change

New: `utils/gal_e1.py`, `docs/icd/e1_code_tables.json`, `docs/icd/verify_e1_tables.py`,
`tests/test_e1_codes.py`, `tests/test_e1.py`, `utils/nav/inav.py`, `tests/test_nav_inav.py`.
Changed: `utils/signal_interfaces.py`, `utils/nav/symbols.py`, `utils/nav/ephemeris.py`,
`utils/observables.py`, `utils/multi_signal.py`,
`configs/transmitting_prns.yml`, notebooks 00 to 02, `README.md`, `docs/DECISIONS.md`.
Not changed: `utils/bpsk_correlation.py`, `utils/code_components.py`, the `gnss-tools` submodule.

## 5. Open questions

All five questions are answered (2026-12-02). The answers are in `docs/DECISIONS.md`, D-125.

| Id | Question | Answer |
|---|---|---|
| OQ-E1 | Names of the class and the type id? | `GalE1` and `"GAL_E1"`, as `GAL_E5A`. |
| OQ-E2 | Link and band? | `LinkId.L1` and the `L1` band. No `E1` link or band. |
| OQ-E3 | Bandwidth model? | Narrow band (BOC(1,1)) by default; full CBOC through `boc61`. |
| OQ-E4 | Base branch? | `fix/signal-model-d105`. |
| OQ-E5 | Keep E1-B as a component now? | Yes, ready for integration at once. The user wants navigation data as soon as possible, so I/NAV decoding is Phase P4, next after tracking. |

## 6. Status

### P0 (2026-12-02)

- `docs/icd/e1_code_tables.json` was written by `docs/icd/verify_e1_tables.py --extract` from
  the ICD Issue 2.2 PDF attachments C7_E1B.txt and C8_E1C.txt. The check script says: 100 codes
  of 4092 chips, all different; CS25_1 agrees with the ICD binary; every chip agrees with the
  ICD attachments. The Gal-E1 hex tables agree with the ICD for all 100 codes too.
- Test baseline (Windows PC, Python 3.13, head a26a78f, `uv run --no-sync pytest -q
  -p no:cacheprovider --continue-on-collection-errors -rfEs`, 34 min): **15 failed, 1951
  passed, 4 skipped, 5 xfailed**. All 15 depend on the platform, not on the logic:
  - 14 in `test_tracking_regression.py` (L1 C/A, L2C, L5, B2a, L1C goldens): differences of
    about 1e-7 (float32 rounding) against a 1e-9 tolerance. The goldens were made on Linux.
  - `test_orbit_products.py::test_sp3_path_matches_where_gnss_tools_looks`: the test expects
    `/tmp/...`, and Windows gives `\tmp\...`.
  After P2, the same 15 fail and nothing else in those two files fails.

### P1 (2026-12-02)

`utils/gal_e1.py` and `tests/test_e1_codes.py` (17 tests pass). The CBOC signs were checked
against ICD Eq. 12: CBOC(+) on E1-B, CBOC(-) on E1-C, and E1-C enters the composite with a
minus sign (`E1C_COMPOSITE_SIGN`).

### P2 (2026-12-02)

`GalE1` in `utils/signal_interfaces.py`, the `GAL_E1` and `GAL_E1:wb` policies, the `GAL_E1`
rows in `utils/nav/symbols.py`, `synthetic.generate_e1_samples` (written from Eq. 12), and
`tests/test_e1.py` (25 tests pass). Results:

- The E1-C replica carries the composite minus sign. After the CS25 sync, `symbols.extract`
  gives the E1-B symbols with the ICD sign, with no 180 degree ambiguity.
- A BPSK replica (the first Gal-E1 version) peaks about 0.5 chip off; the BOC(1,1) replica
  peaks at zero lag, and the delay loop holds the true code phase within 0.02 chip.
- The narrow-band replica keeps alpha^2 = 10/11 of the power. The wide-band variant
  (`boc61=True`, components E1B61 and E1C61) locks on a full CBOC signal at 25 Msps.
- Not done yet: `observables.BAND_FREQ_HZ`, `transmitting_prns.yml` and the notebooks (P3).

### P3 (2026-12-02)

Changed: `observables.BAND_FREQ_HZ["GAL_E1"]`, `GAL_E1` in `configs/transmitting_prns.yml`
(RINEX 4 `INAV` records), `GalE1` in `configs/pipeline_gui.yml` (L1 band, off by default so
that batches with `signals: null` do not add it, and in `navigation_unsupported` until P5),
notebook 01 (acquisition: 4 ms replica, 2 ms blocks, 10 blocks, p_fa 1e-3 from Gal-E1; delay
loop: the B1C double estimator, because one 0.5 chip loop lost about 11 dB on BOC(1,1), D-070;
`COHERENT_DURATION_MS = 4` for E1, so the output arrays have the right size). Notebook 00 is
band-based and needs no change. New test: the double estimator tracks E1 on the main peak.

Real data, notebook 01, 60 s each:

| Collect | Rate | Satellites tracked 60 s | C/N0 [dB-Hz] | CS25 synced | Notes |
|---|---|---|---|---|---|
| `haleakala` RX7 (2021-06-12) | 5 Msps | E04 E11 E24 E25 E31 E36 | 35 to 48 | 98 to 99 % of epochs | No lock lost. |
| `20261110_ARGO_GroundTest` l1_a1_424s | 5 Msps | E04 E14 E19 E21 E23 E28 E31 | 33 to 42 | 91 to 99 % | E21 lost lock once and reacquired. |
| `20261102_HERON_Payload` l1_radio_2_rf_a_60s | 15 Msps | none | - | - | GPS L1 C/A does not acquire either: the collect has no usable signal. |

On both good collects, the E1-B symbols are on the real axis (5 to 27 times the quadrature
axis) and the carrier coherence is 0.96 to 1.00. Tracking files:
`D:\01_Data\outputs\tracking\haleakala\RX7_GAL_E1_0-60s.h5` and
`D:\01_Data\outputs\tracking\20261110_ARGO_GroundTest\l1_a1_424s_GAL_E1_0-60s.h5`.

### P4 (2026-12-02)

New: `utils/nav/inav.py` (I/NAV page sync, de-interleave, Viterbi, CRC-24Q, words 0 to 6,
ephemeris assembly) and `tests/test_nav_inav.py`. `GalEphemeris` in `utils/nav/ephemeris.py`
gets `bgd_e1e5b`, `nav_message` and `group_delay_e1_s()`. `utils/decoded_week.py` accepts
`"I/NAV"`. Real data: 13 decoded ephemerides agree with the IGS BRDC RINEX 3 file to within
4e-12 (relative). The decoded weeks are 2161 (Haleakala) and 2444 (ARGO).

### P5 (2026-12-02)

Changed: `utils/multi_signal.py` (`decode_inav_stream`, `decode_inav_channel`, `GAL_E1`
dispatch), `utils/observables.py` (`anchor_from_inav`, `inav_anchor_symbol_index`, E1 group
delay -BGD(E1,E5b)), notebook 02 (`GalE1`, 4 ms code period, `"I/NAV"`), and
`navigation_unsupported: []` in `configs/pipeline_gui.yml`. New: `tests/test_e1_navigation.py`.
The time anchor is word 0 or word 5; word 6 has no week number. Minimum track duration is
40 s: a 30 s subframe sends each word type 1 to 5 once, plus one 2 s page and about 2 s of
pull-in. 60 s files hold a little less than 60.0 s, so 60 s is too long a minimum.

Real data, E1 only:

| Collect | Decoded | Fix | Check |
|---|---|---|---|
| ARGO 20261110 `l1_a1_424s` | 7 of 7 | 37.0799 N, 77.9475 W, 93 m | 9.2 m from the GPS L1 C/A fix of the same collect, 2.5 m residual RMS |
| `haleakala` RX7 | 6 of 6 | 20.7063 N, 156.2570 W, 3062 m (the summit) | 2.0 m residual RMS |

No pass or fail is given: the position limit is still open (D-067).

Findings:
- The ARGO site is in Virginia. The Boulder a-priori position of notebook 02 still converges,
  but the offset that it prints is meaningless for ARGO.
- The collect ids are 4 s (ARGO) and 120 s (Haleakala) off the decoded GPS time.
- `tests/test_e1.py::_loop_params()` (one delay loop, no subcarrier loop) diverges after
  about 1.2 s; the test checks only the first 1.2 s. Notebook 01 uses the double estimator
  and is not affected.

Not done: the E1-C C/N0 cell of Gal-E1, and E1 in the combined fix (notebook 02 section 10).
