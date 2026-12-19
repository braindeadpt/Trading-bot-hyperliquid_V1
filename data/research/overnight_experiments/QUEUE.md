# Overnight queue — items testable under research_program.md rules

> **QUEUE IDLE since 2026-12-19 — no READY entries.** Owner audit of
> 2026-12-19 closed every remaining active or reopenable entry (reasons
> dated per entry below); Q10 is PARKED pending an explicit owner decision.
> The nightly wrapper keeps running, finds nothing READY, writes an `idle`
> status and exits rc=0 — that is the healthy steady state, not a failure.

Curated from `docs/ops/RESEARCH_BACKLOG.md` against the data actually on disk as
of **2026-09-09**. One entry per experiment family: hypothesis, harness
(CLI/config-dict surface only — no strategy-code edits), fixed window set,
and the evidence bar the verdict must clear. The runner
(`scripts/research/overnight_runner.py`) executes families in queue order.

**Registry cleanup 2026-09-10:** TrendFollow, MeanReversion, DonchianBreakout,
FundingArbitrage, CVDOrderFlow(+P90), RangeGrid, TrendPyramid, SFPReversion and
VARejection were removed from `_STRATEGY_REGISTRY` (verdicts in
`docs/ops/RESEARCH_BACKLOG.md`). They no longer instantiate — do NOT wire queue
entries or families for retired names; class files remain importable for
research harnesses that reference them directly.

**Window-set guarantee (K=4 floor, enforced per entry):** every READY entry
must declare a window set yielding **at least 4 non-overlapping windows** —
the exact paired sign-flip noise gate cannot pass at K=3 (all-positive
floors at p=2^-3 = 12.5% > alpha=0.10), so a K<4 session can only ever
print INCONCLUSIVE/DISCARD. Entries whose data coverage cannot produce 4
valid windows yet are **BLOCKED with an explicit reopen date**. A data gap
that kills a window mid-session is not a planning failure: the no-evidence
rule demotes the verdict honestly (Night 1 precedent). A K=4 window set is
necessary but not sufficient — the aggregate n>=30 gate still binds.

**Status 2026-12-19: IDLE — nothing READY.** (Historical: Q6 ran first as
session A; Night 3 stayed coverage-gated until its 2026-12-19 closure.)

## Data facts measured today (2026-09-09)

| Fact | Value | Consequence |
|---|---|---|
| Real liquidation feed (okx+bybit) | 46,891 events 2026-08-09..2026-09-09, but **one gap 08-19..08-28 (0 events)** — 20 effective days | flush recheck trigger (30d) **NOT YET MET on continuous coverage** — the watchdog supervisor fires it; the overnight runner must not duplicate it (different job: shadow-live comparison, not grid) |
| DVOL (Deribit, E: research DB) | BTC/ETH daily closes **2026-06-14..09-09** — 88 days each, 176 rows | Night 3 **BLOCKED** until ~2026-10-08 (K=4 floor unreachable before) |
| Predicted funding, last 30d | mean \|predicted\| = 0.000087; 1 day ≥ 0.0005 | SpotPerpCarry reopen gate **NOT MET** — measured, do not re-litigate |
| Candles for backtests | live `bot.db` 1m has 556k rows; research DB candle tables are empty | families must assemble the backtest DB from the live DB (the flush harness already does) |
| L2 books (E:) | stale since ~08-10 (bot idle) | maker-fill / zone-approach work remains blocked |

## Night 1 — flush_fade grid — CLOSED (2026-09-09)

**Result: 3× DISCARD** (`delay=0/1/5 stopout=OFF`; artifact
`20260909_121824_flush_fade.json`). Every variant improved most windows but
every PF<1 — improved-but-still-losing is not an edge. Window reality: 10d
windows over 08-09..09-09; W2 (08-19..08-28) had ZERO real liquidation
events (feed gap, bot idle) → excluded as no-evidence by the runner.
**K=3 valid windows is structural for this family on this data — and at
K=3 the noise gate mathematically cannot pass.** Any future flush_fade
confirmation needs 4 clean windows first (prerequisite: ~30d continuous
feed collection, tracked by the watchdog supervisor, not this queue).

- **Hypothesis (fixed):** the stop-out bypass alone (`delay=0 · OFF`) removes
  the exit loop; every confirmation delay dilutes that edge.
- **Harness:** `python scripts/research/overnight_runner.py --family flush_fade`
- **Window set:** 2026-08-09..2026-09-09, split 10d → 4 non-overlapping
  windows (3 valid after the feed gap).
- **Budget actual:** 4 cells × 4 windows = **16 runs OK** (the original
  "6 × 4 = 18" was an arithmetic error — the 6-cell grid would have cost 24
  and breached the cap; the session ran baseline + 3 variants).

## Night 2 — VWAP per-symbol thresholds (backlog §1.3) — CLOSED (2026-09-09)

**Result: both variants DISCARD** (2 DISCARD · 0 KEEP; artifact
`20260909_173039_vwap_thresholds.json`). Variant as a whole improved 1/4
windows with PF<1 — the gate is right. Per-symbol forensics (the real
finding): HYPE baseline 2.5σ n=50 pnl=−108.49 → 3.0σ n=39 pnl=+5.34
(−2.17→+0.14 per trade), but the improvement concentrates in W2 (+137.82);
W3/W4 stay slightly negative. "Less bad" is not an edge; a HYPE-only
deeper dive belongs in the backlog, not the queue.

- **Hypothesis:** a single 2.5σ threshold treats BTC and HYPE as the same
  animal; HYPE plausibly needs ≥3σ.
- **Harness:** new family `vwap_thresholds` (config-dict override of
  `strategy.vwap_deviation` per symbol — allowed surface). Wired and run.
- **Window set:** 2026-05-18..2026-09-08, split 30d → 4 non-overlapping
  windows (K=4 floor met by construction).
- **Budget:** 3 × 4 = **12 runs OK**.

## Q6 — HYPE-only VWAP refinement (§1.3 phase 2) — CLOSED 2026-09-11, all cells DISCARD

**Session A (artifact `20260911_090104_hype_vwap_refine.json`):**
z=3.5 → net −406.32 n=370 PF 0.827, improved 4/6 → DISCARD (PF<1).
z=4.0 → net −432.31 n=348 PF 0.804, improved 4/6 → DISCARD (PF<1).
**Session B (artifact `20260911_133915_hype_vwap_refine.json`):**
volume_surge=2.0 → net −730.29 n=418 PF 0.753, improved 0/6 → DISCARD.

Conclusion: two variants did improve 4/6 windows vs baseline (−563.52) but
every cell still loses money net of tier-0 fees — less-bad is not an edge,
and no remaining preregistered cell exists. Per the kill rule's intent,
§1.3 thin-book refinement produces no exploitable edge in this regime;
no further threshold iteration on this family (fixed steps were
preregistered precisely to prevent grid-shopping).

Grid 4 cells preregistered — baseline 2.5σ / `z_threshold: 3.5` /
`z_threshold: 4.0` / `volume_surge: 2.0` (z stays 2.5) — HYPE-only
overrides, BTC/ETH untouched (control in every cell).

- **Harness (session B — repointed 2026-09-11 after A landed):** `python scripts/research/overnight_runner.py --family hype_vwap_refine --start 2026-03-13 --end 2026-09-08 --symbols HYPE,BTC,ETH --cells 0,3`
- **Window set: 2026-03-13..2026-09-08 split 30d → 6 non-overlapping windows.** W1–W4 read the E: research DB (HYPE 15m+1h from 2026-01-11, ~100% coverage in every planned window; that DB ends exactly 2026-07-10, so W4 seals the seam); W5–W6 read the live `bot.db` — one source per window, preregistered, never mixed mid-window. K=6 makes the sign-flip gate passable (floor p=1/64=0.0156) and aggregate n≥30 clears at every tested parameter (projected n≈45–100).
- **Budget: two preregistered sessions** — A `--cells 0,1,2` (18 runs) = the harness line above; after A lands, repoint the line to B `--cells 0,3` (12 runs); both ≤20, no third session.
- **Kill rule:** no variant improves ≥4/6 windows → §1.3 thin-book hypothesis is dead for this regime, HYPE moves to exclude-candidates, no further threshold iteration (fixed +1σ/+2σ steps and single vs2.0 value prevent grid-shopping).
- **Full design, gate math and the W3/W4-regression warning:** `docs/ops/RESEARCH_BACKLOG.md` → "§1.3 phase 2".

## Night 3 — IV threshold sweep — CLOSED 2026-12-19 (never reopened)

**Closure reason (owner audit 2026-12-19):** the raw material is
VolatilityBreakout + VWAPDeviation — both demoted to shadow on negative
live evidence, so a gate on their trades can at best filter losers, and
filtering losers is not a promotable edge. The canonical 66.7 cut was
itself selected on data overlapping the evaluation windows (selection
contamination). The reopen gate was technically met (DVOL coverage
≥ 115d since ~2026-10-08) but the session never ran — on bots-01 the
overnight container could not see the research DB at all (mount bug,
fixed in `fix/overnight-data-mount`). Closing, not reopening: the
underlying families would need fresh live evidence before any IV-gate
question is worth a window budget again.

<details><summary>Original entry (archived — coverage-gated, accumulator run done 2026-09-09, reopen was auto ~2026-10-08)</summary>

- **Why blocked:** the DVOL feed starts **2026-06-14**. The historical
  05-18..09-08 span predates the feed; clamping to 06-14..09-09 yields only
  **3 windows of 30d** — a K=3 session cannot KEEP by construction (p floors
  at 2^-3 = 12.5% > alpha=0.10). Reopen when DVOL spans ≥ ~115d
  (**~ 2026-10-08**), which also gives W1's IV-percentile labels ≥60d of
  history instead of a cold percentile.
- **Optional accumulator run before then:** permitted only on an
  otherwise-empty night, pre-declared expectation INCONCLUSIVE (n was 13
  over 80d); the verdict is K-capped at INCONCLUSIVE. The default is to wait.
- **Harness:** `python scripts/research/overnight_runner.py --family iv_thresholds --start dvol --end dvol --symbols BTC,ETH,SOL,HYPE --cells 0,1,2` (machine-runnable, wired 2026-09-09 — the span is resolved at run time from the persisted `dvol_daily` coverage, no manual date arithmetic at reopen; the runner enforces the K=4 floor itself and prints `-> BLOCKED (coverage …)` while the feed is still short. Grid {63.3, 66.7, 70}: cells 1..3 vs baseline 0.)
- **Window set:** DVOL coverage (starts 2026-06-14), 30d split — K=4 needs
  coverage >= ~115d.
- **Budget when reopened:** 3 × 4 = **12 runs OK** (3×5=15 still within
  the 20-run cap if coverage passes 120d).

**Accumulator session 2026-09-09 (family `iv_thresholds`, 4 cells × 3 windows,
pre-declared INCONCLUSIVE expectation):** 3× INCONCLUSIVE exactly as the K=3
math requires (sign-flip floor p=0.125 > alpha; artifact
`20260909_201701_iv_thresholds.json`). Direction, honest: the gate prunes
most of the bleed — baseline net=−162.75 (n=174, PF 0.54) → kept net=−42.64
(n=28) @63.3 / −32.70 (n=24) @66.7 / −25.64 (n=17) @70, improved 3/3 windows,
every PF still <1. "Less bad" again — the kept slice still loses. W1 caveat
recorded by the family: n_no_iv=20/41 (cold trailing percentile before the
feed had 30d of history) — those trades are blocked, never silently kept.
Reopen gate unchanged: DVOL ≥ ~115d (~2026-10-08) for K=4; the reopen session
compares the cuts against THIS baseline.

</details>

## Done / pending — Q4/Q5/Q7 all ran 2026-09-10 (verdicts below)

Window guarantee on wiring: the same 05-18..09-08 30d split yields **4
non-overlapping windows** OK (K=4 floor met by construction; data gaps
demote verdicts honestly). Grid cap: **≤5 cells** (see budget rule).
An entry becomes READY only after the family is wired and reviewed.

- **Q4 — VWAP volume-exhaustion inversion (§1.2) — DONE 2026-09-10, all
  cells DISCARD:** reversion wants seller volume dying, not 1.5×
  confirmation. Result: `below_mean` was the best variant yet (net −82.48,
  half the baseline bleed) but still net-negative; `decay` −242.26;
  `no_vol_filter` ablation −368.90 (the surge filter does add selectivity
  value). Direction confirmed, magnitude insufficient.
  Artifact `20260910_231256_vwap_exhaustion.json`.
- **Q5 — VWAP deceleration confirmation (§1.1) — DONE 2026-09-10, all
  cells DISCARD:** waiting for the z-score to stop making new extremes
  costs more than it saves (reversion is fast; late entries get worse
  prices). retrace_0.15 −181.86, retrace_0.30 −243.24, counter_close
  −311.11. Artifact `20260910_231319_vwap_deceleration.json`.
- **Q2 — VB long-only + follow-through (§1.5) — CLOSED 2026-12-19 (owner
  audit; never reopened):** the raw material is VolatilityBreakout, demoted
  to shadow on negative live evidence — a follow-through refinement of a
  demoted family is not promotable; the variant was additionally selected
  on the forensic sample with borderline n even after the full window set.
  **Original entry (archived):** ~~BLOCKED (K=4 floor; reopen
  ~ 2026-12-05)~~ **RIGOR NOTE — the variant was selected on the
  2026-05-18..08-07 forensic sample.** Only windows strictly after 08-07
  count as evidence; the 30d split over 08-07..09-09 yields **1** evidence
  window today. Four post-selection windows of 30d complete
  **~ 2026-12-05** (08-07 + 120d). A 7d-window preregistration over
  post-selection data would technically yield 4 windows today but was **not
  chosen**: per-window n~5-8 makes the sign-flip deltas noise. The n≥30
  path is also borderline (~37 over 120d). Prior forensic slice (selection
  data, never evidence): delayed entry n=37, WR 43.2%, PF 1.11, net +5.13.
- **Q7 — VWAPDeviation exit-economics — DONE 2026-09-10, all cells
  DISCARD:** the loss is NOT exit-side give-back. `exit_z=0.5` recovers
  ~20% (−121.51) but stays negative; `exit_z=0.15` −167.31; `tp_r=1.5`
  −151.09 (TP rarely binds before the z-exit); `hold=2h` −430.16 (cutting
  hold time kills the reversion — it needs the full 4h). Combined with the
  failed entry-side sweeps, VWAPDeviation shows no exploitable edge on this
  dataset from either side of the trade.
  Artifact `20260910_231229_vwap_exit_econ.json`.
  - **Window set:** 2026-05-18..2026-09-08, 30d split → 4 non-overlapping
    windows (same fixed set as Night 2 — chosen once, never per-result).
  - **Budget:** 5 × 4 = **20 runs** (at cap; run alone).
  - **Evidence bar:** standard KEEP rules; note exit-side variants shift n —
    a cell that cuts n below 30 is INCONCLUSIVE by construction.
- **OIR real-window re-gate — CLOSED 2026-12-19 (owner audit):** the
  underlying family (Q14) already closed all-DISCARD with the allowed
  single reopen never exercised; L2 collection froze 2026-10-08 and the
  VWAP-fade raw material is demoted shadow. ~~(parked → data-blocked):
  real OIR exists in `hyperliquid.db` `l2_snapshots` (~1.7M rows, window
  ending 09-09). A 30d split over the L2 window yields **2 windows** —
  K=4 needs ~60+ more days of continuous collection (bot running).
  Revisit ~ 2026-11-28 at the earliest.~~

## Q9 — sma_rebalance ("Trend Rebalance Map [Herman]" port) — DONE 2026-09-11, all cells DISCARD

- **Result:** the "80% winrate" does not port to crypto perps under
  tier-0 costs. Baseline (author params adapted): net −176.67, n=200,
  PF 0.85. Stricter separation (0.30%) is the least bad (−131.61,
  PF 0.88) — the filter does add selectivity but not enough to reach
  PF>1. Looser filter −197.63; locked TP identical to dynamic;
  fixed bracket worst (−329.54, PF 0.80). Consistent with every other
  candle-only family on this dataset.
  Artifact `20260911_162054_sma_rebalance.json`.

- **Hypothesis:** a pullback re-entry toward the slow SMA — close crosses
  back over SMA50 while SMA50 < SMA200 (long) or SMA50 > SMA200 (short),
  gated on a minimum SMA separation — carries edge on crypto perps, i.e.
  the author's "80% winrate" survives OUR harness: tier-0 costs, intrabar
  SL resolution, and the paired noise gate.
- **Harness:** `python scripts/research/overnight_runner.py --family
  sma_rebalance --start 2026-05-18 --end 2026-09-08`
- **Window set:** 2026-05-18..2026-09-08, 30d split → 4 non-overlapping
  windows (same fixed set as Night 2 / Q4 / Q5 / Q7).
- **Grid (5 cells = 20 runs, at cap):**
  1. baseline — sep 0.15%, TP=SMA200 dynamic, SL=1R
  2. sep 0.30% (stricter trend filter)
  3. sep 0.05% (looser — does the gate add value?)
  4. TP=SMA200 locked-at-entry
  5. TP=fixed 1.5%, SL=fixed 0.75%
- **Source:** candle-only — no L2/tape needed. Pine semantics mapped
  faithfully (close-fill entries, TP on bar extremes, hard SL intrabar).
- **Evidence bar:** standard KEEP rules + Bonferroni alpha_eff=0.025
  (4 variants). High-WR/low-PF is a possible honest outcome — WR is a
  diagnostic, the verdict is PF/net as always.
- **Expected verdict:** unknown — the family is candle-based (the class
  that keeps dying), but the entry logic is genuinely different (re-entry
  into separation, not deviation fade). No priors claimed.


## Q10 - toptrader_fade (contrarian port of TopTraderFlow) - PARKED 2026-12-19 (owner audit — was WIRED 2026-09-11, BLOCKED bias-feed coverage)

**PARKED, not READY — does not run.** The reopen date (~2026-10-05) passed
months ago and the bias feed is now continuous, but the preregistered sweep
showed the pilot sign does not survive window discipline even before the
gap problem, and the raw material (TopTraderFlow) is shadow-only. Parked
pending an explicit owner decision: either close it (same raw-material
argument as the 2026-12-19 closures) or re-audit feed continuity and
un-park deliberately. The nightly wrapper never picks it up either way —
PARKED is not a READY token.

- **Status:** family wired (`toptrader_fade`, 5 cells) + bespoke replay
  `scripts/research/toptrader_fade_replay.py` (entry at first 1m open after
  the sample - no lookahead; intrabar SL-before-TP; hourly funding charged
  from live bot.db; tier-0 taker both sides; $1000 fixed notional).
- **Why BLOCKED:** `top_trader_bias_samples` looked continuous (08-11..09-11,
  42k rows) but has a **380h hole 08-15..08-31** plus a 71h hole
  09-01..09-04. A 4x7d preregistered split over 08-12..09-08 yields W2 with
  ZERO samples. Effective continuous coverage is ~2026-09-04 onward
  (~1 week). K=4 with 7d windows needs 28 clean days - **reopen
  ~2026-10-05**, later if the feed gaps again (collector runs inside the
  live pipeline; bot must stay up - same prerequisite as L2/OIR gating).
- **Pilot disclosure (recorded, not evidence):** a baseline smoke run over
  the full hole-y span printed net +368 across 4 symbols (HYPE +248,
  ETH +201, PF>1). The subsequent PREREGISTERED 4x7d sweep over the same
  span gave baseline net **-398.06, PF 0.79** (windows +232 / 0 / -1040 /
  +409) - the pilot sign does not survive window discipline, and W2 was
  empty anyway. Sweep artifact `20260911_183427_toptrader_fade.json`:
  thr=0.7 DISCARD, thr=0.85 DISCARD, minW3 DISCARD (filters nothing - avg
  wallets 3.3-4.6 already >=3), sl3/tp1.5 INCONCLUSIVE (PF 1.04). **These
  results are structurally invalid as evidence** - the gap makes windows
  non-comparable. Grid frozen; the reopen session reruns all 5 cells on
  clean data.
- **Hypothesis (fixed):** extreme aggregate top-wallet bias reverts -
  fading |net_bias| >= threshold is net-positive under tier-0 costs +
  real funding. Shadow PF 0.002 is the prior, not proof.
- **Harness:** `python scripts/research/overnight_runner.py --family
  toptrader_fade --start <last-28-clean-days> --end <today> --symbols
  BTC,ETH,SOL,HYPE --split-days 7`
- **Grid (5 cells = 20 runs, at cap):** thr 0.55 / 0.70 / 0.85 /
  0.55+min_wallets>=3 / 0.55 with sl 3.0%/tp 1.5%.
- **Evidence bar:** standard KEEP rules + Bonferroni alpha_eff=0.025;
  aggregate n>=30; funding coverage reported per cell.


## Q11 - cvd_vwap ("Anchored Rolling CVDVWAP Signal" port, fmzquant) - DONE 2026-09-14, all cells DISCARD

- **Result:** first family in the program to post positive aggregate nets —
  and still DISCARD on every cell, on window discipline. Baseline
  (roc=8%, author's params) fired only **2 trades in 113 days** (net
  +492, PF=inf) — the published params basically never trigger on 15m
  crypto bars. Variants: roc=4% +142/n=19/PF 1.19; roc=2.5% +672/n=33/
  PF 1.76; noCVD +100/n=20; noAVWAP +157/n=19. But per-window: roc=2.5%
  was +200 / **-419** / -15 / **+907** — all profit concentrated in W4
  (08-16..09-08). No strict majority of improved windows + losing
  windows vs a 0-trade baseline => catastrophic-window/no-majority
  DISCARD. Momentum continuation exists in some regimes but shows no
  robust edge here. Artifact `20260914_223820_cvd_vwap.json`.

- **Source:** `fmzquant/strategies` repo, "基于锚定滚动CVDVWAP的信号策略 /
  Anchored-Rolling-CVDVWAP-Signal-Strategy" (Pine). Picked as the one
  candidate in the repo using a non-price-only signal dimension.
- **Honest disclosure of the port:** the author's "CVD" is
  `cum(volume - sma(volume, 20))` — a volume-anomaly accumulator, NOT
  true buy/sell delta. No L2/tape needed; candle `volume` suffices.
  dip→short / rip→long is MOMENTUM (author's semantics kept, not a fade).
  Entries at signal-bar close (Pine process_orders_on_close). Opposite
  signals while open are dropped (Pine would reverse) — documented diff.
- **Hypothesis (fixed):** large 7-bar moves (|roc| >= thr) that are
  volume-anomaly-confirmed and on the far side of the anchor-VWAP
  continue to a 2R target before hitting the 200-bar extreme stop —
  i.e. momentum continuation survives tier-0 costs on crypto 15m.
- **Harness:** `python scripts/research/overnight_runner.py --family
  cvd_vwap --start 2026-05-18 --end 2026-09-08 --symbols BTC,ETH,SOL,HYPE`
  (light_replay, 15m bars, intrabar 1m SL resolution, tier-0 taker
  0.045%/side + 2bps slip, per-symbol isolated sizing 1%).
- **Window set:** 2026-05-18..2026-09-08, 30d split -> 4 non-overlapping
  windows (same fixed set as Night 2 / Q4 / Q5 / Q7 / Q9).
- **Grid (5 cells = 20 runs, at cap):**
  1. baseline — author's: roc_thr=8.0%, cvd+avwap filters, tp 2R, sl 200-bar
  2. roc_thr=4.0% (15m crypto bars move less than the author's daily bars)
  3. roc_thr=2.5% (does the threshold matter at all?)
  4. roc_thr=4.0% + noCVD (ablation — is the volume-anomaly gate real?)
  5. roc_thr=4.0% + noAVWAP (ablation — is the side filter real?)
- **Sample-size disclosure (measured at wiring):** smoke run of cell 2
  (roc=4%) over 08-16..09-13 on 4 symbols gave 8 trades. Aggregate
  n>=30 for KEEP is plausible only at the looser thresholds; if all
  cells land n<30 the session's honest ceiling is INCONCLUSIVE —
  DISCARD still applies whenever PF<=1.
- **Evidence bar:** standard KEEP rules + Bonferroni alpha_eff=0.025
  (4 variants vs baseline).
- **Expected verdict:** prior LOW-MED — momentum continuation is a
  different entry logic than every closed family (all were fades or
  threshold gates), but it remains candle-derived on the dataset where
  ~30 candle cells have already died.


## Q12 - cvd_vwap_adx (Q11 momentum + trend-regime gate) - DONE 2026-09-15, all cells DISCARD, family CLOSED

- **Result:** the ADX(14,15m) gate did NOT isolate the trending regime.
  roc=2.5%+adx>=25: +200.6 / **-343.5** / +46.0 / +906.9 — W2 bleed cut
  from -419 to -343 but not eliminated (13 of 15 W2 trades still fired:
  ADX is direction-agnostic — sharp countertrend moves are also high-ADX).
  adx>=20: -338; adx>=30: -477 (worse). roc=4%+adx>=25: W1 flips
  negative (-165 vs +201 ungated) and W3 goes to 0 trades. No strict
  majority of improved windows anywhere -> DISCARD x4.
  Artifact `20260915_015542_cvd_vwap_adx.json`.
- **Mechanism conclusion (recorded):** the edge is real only in
  macro-trending regimes (W4: 36% aggregate move). A 15m-bar ADX gate
  cannot predict that regime — it fires locally on any strong move,
  including ones that chop back. A slower regime filter (daily
  SMA200-side / 30d realized trend) could isolate it, but that is
  iteration #3 on already-seen data — garden of forking paths. Per the
  pre-registered failure modes, the family CLOSES here.

- **Motivation (honest, post-hoc but mechanism-driven):** the Q11
  diagnostic correlated per-window PnL of roc=2.5% with window
  trendiness: |move| 13.7/4.1/2.6/36.3% and path-efficiency
  0.028/0.008/0.005/0.060 map onto PnL +201/-419/-16/+907 — profit
  concentrated where trend existed. The gate hypothesis predates the
  observation (time-series momentum needs trend; canonical filter
  ADX(14)>=25). We measured a mechanism, not a tuned parameter — but
  this disclosure stays on record: the family enters its second session
  having seen the data once.
- **Hypothesis (fixed):** dip/rip signals (roc>=thr, CVD+AVWAP filters
  as in Q11) taken ONLY when ADX(14,15m) >= adx_min are net-positive in
  a strict majority of windows under tier-0 costs — i.e. the chop-
  regime bleed (W2/W3) is removed while the trend-regime edge survives.
- **Harness:** `python scripts/research/overnight_runner.py --family
  cvd_vwap_adx --start 2026-05-18 --end 2026-09-08 --symbols
  BTC,ETH,SOL,HYPE` (identical harness/costs/windows as Q11).
- **Grid (5 cells = 20 runs, at cap):**
  1. baseline — roc=2.5%, no gate (Q11 cell 2 rerun as control arm)
  2. roc=2.5% + adx>=25 (canonical)
  3. roc=2.5% + adx>=20 (looser)
  4. roc=2.5% + adx>=30 (stricter — monotone effect check)
  5. roc=4.0% + adx>=25 (effect must not depend on observed-best thr)
- **Evidence bar:** standard KEEP rules + Bonferroni alpha_eff=0.025.
- **Failure modes anticipated (pre-registered):** if the gate merely
  retro-selects W4, per-window n collapses -> INCONCLUSIVE ceiling;
  if chop-bleed persists through the gate -> DISCARD; either is a
  legitimate outcome and the family then CLOSES.


## Q13 - wallet_markout_flow ("Public Trader Identity" methodology port) - PHASE A pending (data accumulating)

- **Source:** arXiv 2608.04373 (wallet-level L4 study, 17.1B messages,
  147k HL wallets) + Research Square rs-10147582 ("Binance Leads, but
  Some Wallets Anticipate" — signed markouts M_i(h) = d_i x
  (m(t+h)-m(t))/m(t) x 1e4 at h=2/5/10s, split-sample quintile
  persistence). Both papers share one primitive we now collect:
  **signed markouts of taker fills**.
- **Data:** `wallet_fills` table in research DB (E:) — populated by
  `scripts/research/wallet_fills_collector.py` (scheduled task
  `Hyperliquid-Wallet-Fills-Collector`, hourly). Fills carry `crossed`
  (maker/taker), `side`, `dir`, `sz`, `px`, `time`, `closedPnl`.
  Universe = 69 leaderboard wallets (durability-selected, not random —
  the paper used all wallets; ours is conditioned on already-profitable
  traders, which is FINE for the question "is there an informed
  sub-cohort" but must be disclosed).
- **Honest limitation:** the papers score at 2-10s horizons using L4
  book data; we have 1m candles -> our markout horizons are
  **5m / 15m / 1h**. Persistence at longer horizons is a different
  (and weaker) claim than 10s alpha — recorded, not hidden.
- **Phase A — screening (measurement, zero strategy budget):**
  per-wallet notional-weighted signed markout over the accumulated
  fills at h=5m/15m/1h; split the sample in half by time and compute
  Spearman rank correlation of wallet rankings between halves.
  **Unlock rule for Phase B:** rho >= 0.30 with >= 20 wallets having
  >= 30 taker fills in EACH half, at >= 1 horizon. If persistence is
  absent the question is dead — no strategy family gets wired.
  Pilot (recorded, not evidence): first 10-wallet screen gave
  rho=-1.00 on n_wallets~7 — meaningless sample, exactly why Phase A
  exists. Second run (2026-09-17, 73.5k taker fills / 68 wallets)
  still NOT MET: n_wallets=5 pass the >=30-fills-per-half filter.
  **Data-integrity fix applied:** candles_1m had a gap 08-15..09-01 in
  the research DB (live bot.db had it — backfilled +91k rows); the
  markout now rejects reference candles older than the fill or far
  short of the horizon (the stale-close artifact produced a bogus
  -1905bps outlier pre-fix). Universe widened 69 -> 251 wallets
  (top-150 allTime vlm union top-100 month pnl).
- **Phase B — signal family (only if Phase A unlocks):** freeze the
  top-markout decile ("informed") and bottom decile ("toxic") cohorts
  on the scoring window; signal = net aggressive notional of the
  informed cohort over trailing 15m; enter WITH informed flow.
  Hypothesis (fixed): informed-cohort aggressive flow predicts forward
  mid moves beyond tier-0 costs on BTC/ETH/SOL/HYPE.
  Harness: new replay `topwallet_flow_replay.py` (same entry/cost/funding
  conventions as `toptrader_fade_replay.py`).
  Window set: 7d splits strictly AFTER the scoring freeze — scoring
  data is selection, never evidence (Q2 precedent).
  Grid cap: 5 cells (e.g. cohort decile 10/20%, trail 15m/30m,
  follow-vs-fade ablation). 5 x K windows <= 20 runs.
- **Coverage gate:** Phase A needs >= 20d of clean `wallet_fills`
  (coverage starts ~2026-08-21 -> ALREADY MET ~09-10, but keep
  accumulating to widen the second half); Phase B needs the freeze
  + >= 4 post-freeze 7d windows -> earliest realistic evidence session
  ~2026-10-15 if the collector stays clean.
- **Kill criteria (pre-registered):** Phase A rho < 0.30 -> dead,
  wallets carry no persistent informed flow at our horizons; Phase B
  all-DISCARD -> cohort effect does not survive costs; either way the
  collector keeps running (data is cheap, markouts feed future work).

- **AMENDMENT 2026-10-07 — Phase A closed: FAIL.** The "data is cheap"
  assumption above was invalidated by measurement: the collector cost
  ~325 MB/day (`top_trader_fills` table + autoindex + `idx_ttf_coin_time`
  + the now-dropped `idx_ttf_wallet_time`, dbstat over dated backups;
  ~305K rows/24h) of the ~444 MB/day total research-DB growth. The
  `wallet-fills` pm2 app was stopped and deleted (definition preserved
  in `ecosystem.config.js`). Phase A was then run under a fixed
  pre-registered methodology (usable window = candle coverage ∩ fill
  range clipped by the 1h horizon; per-symbol gap audit; 10,000-perm
  diagnostics) — `docs/archive/Q13_PHASE_A_RESULT_2026-10-07.md`. Result:
  **rho = +0.055 / −0.070 / −0.255 at 5m/15m/1h, n_wallets = 53/51/53 —
  rho < 0.30 at every horizon with sufficient n → FAIL.**
  Q13 is dead; Phase B not unlocked. The collector stays OFF unless the
  owner explicitly decides otherwise; restart would need a new question,
  not inertia. Caveat (audit 2026-10-07, see the result doc): the split boundary
  fell inside the 124.7h migration gap, so scored half 2 spans ~8 days vs ~8.5
  months for half 1 — reduced power; verdict by the pre-registered rule stands.


## Q14 — vwap_fade_oir_liq: order-flow gates on VWAP fades — CLOSED (2026-09-17)

**Result: 4× DISCARD** (artifact `20260917_171810_vwap_fade_oir_liq.json`,
20 runs, K=4 windows 08-29..09-17 @5d). Baseline over the span was
+135.79 (n=64, PF=1.39) — profitable on this window set, though the last
window (09-13..17) was −59.89. No variant cleared the preregistered gates:

| Cell | net | n | PF | improved | Verdict |
|---|---:|---:|---:|---|---|
| oir_move_0.4 | +128.23 | 25 | 2.44 | 2/4 | DISCARD (n<30, p=0.56) |
| oir_fade_0.2 | +117.75 | 29 | 1.88 | 2/4 | DISCARD (n<30, p=0.56) |
| liq<50k_15m | +36.22 | 46 | 1.14 | 1/4 | DISCARD (p=0.81) |
| oir_fade_0.2+liq | −42.00 | 14 | 0.51 | 1/4 | DISCARD (p=0.94) |

**Reading:** the declared n-risk materialized — the OIR gates cut trades
64→25-29 while *retaining* most PnL (PF 1.9-2.4 vs baseline 1.39), the
signature of a filter that removes tail losses, but 2/4 windows + n<30 +
p≥0.56 cannot KEEP under the noise gate. `oir_move_0.4` (production
semantics: fade only while the book still pushes the deviation) was the
least-bad cell — counterintuitive vs the literature hypothesis, which lost
more the stricter it filtered. Per the kill criteria the family is closed;
the OIR-filter signature may merit ONE reopen at ~40d contiguous coverage
(~2026-10-10) with 10d windows for adequate n — anything beyond that is
grinding a dead family.

**Origin:** live-paper autopsy of VWAPDeviation (41 closed trades, −185.52):
the reversion mechanic is profitable when it fires (14 `vwap_reverted`
exits = **+451.28**) while 6 `stop_loss` exits = **−457.82** and 13
`max_hold` exits = −137.79. Classic mean-reversion tail — the question is
not "does the fade work" but "can we refuse the fades that run over us".
The 40-cell refinement program (Q4/Q5/Q6/Q7/thresholds/exit-econ) never
tested order-flow gates because the light replay carries no L2 feed — the
gate below reads `l2_snapshots`/`liquidation_events` directly by timestamp
(harness-local `_OirLiqGate`, never shipped to src/).

**Evidence hint (not proof — n=41, one −204 HYPE outlier):** reverted
entries averaged raw OIR +0.28 vs stopped entries −0.30; the HYPE −204
stop sat in an ask-heavy book during an active cascade.

- **Hypothesis (fixed):** fade entries are safer when (a) the book is no
  longer pushing the deviation (oir_mode="fade": short requires oir ≤ −thr,
  long requires oir ≥ +thr), and/or (b) no aligned liquidation cascade is
  active (short fade vetoes when "short" liquidations > threshold in the
  trailing 15m — forced buying fuels the pump being faded).
- **Harness:** `python scripts/research/overnight_runner.py --family vwap_fade_oir_liq --start 2026-08-29 --end 2026-09-17 --split-days 5 --symbols BTC,ETH,SOL,HYPE`
- **Grid (5 cells = 20 runs, session cap):** baseline / oir_move_0.4
  (production-confirm semantics, never exercised with real L2) /
  oir_fade_0.2 / liq<50k_15m / oir_fade_0.2+liq<50k_15m.
- **Window set (dual-coverage bound):** `l2_snapshots` spans 07-10→09-17
  (~3.1M rows, all 4 symbols) but `liquidation_events` has a zero-event
  gap 08-19..08-28 — a liq-veto leg in a gap window would silently never
  fire = fabricated pass, so the span starts 08-29. 5d splits over
  08-29..09-17 → **K=4**: 08-29..09-03, 09-03..09-08, 09-08..09-13,
  09-13..09-17. Windows containing the liq gap are excluded a priori.
- **Evidence bar:** standard KEEP (paired sign-flip + bootstrap + dd gate,
  Bonferroni over 4 variants) AND aggregate n≥30. **n-risk declared:**
  ~20d of fades may land under n=30 → verdict honestly caps at
  INCONCLUSIVE and the family re-opens when coverage extends to ~40d
  contiguous (~10-10) for 10d windows.
- **Kill criteria:** all-DISCARD → VWAP-fade order-flow hypothesis dead;
  the execution path stays empty and the family joins the closed list.


## NOT testable tonight — gate status table

| Item | Gate to reopen | Status |
|---|---|---|
| SpotPerpCarry | 30d mean \|predicted\| ≥ 0.0008 ∧ ≥5 days ≥ 0.0005 | **NOT MET** (0.000087; 1 day, 2026-09-09) |
| FundingMomentum | ≥8 funding sign flips / 30d | near-zero same-sign regime persists — re-measure when \|predicted\| rises |
| FundingArbitrage | — | **CLOSED 2026-12-19** — frequency gate never met and the strategy was retired from the registry 2026-09-10; no harness to gate |
| Liq-map veto/fuel (§1.4, §1.6) | — | **CLOSED 2026-12-19** — needs L2 zone data; collection frozen 2026-10-08 and the underlying fade families are closed/demoted |
| flush recheck (30d continuous liq feed) | — | **CLOSED 2026-12-19** — Night 1 established K=3 is structural for this family and the flush grid closed 3× DISCARD; a coverage recheck only re-measures a closed family (the watchdog supervisor's copy is retired separately) |
| ret_lag fade (reversion) | — | **CLOSED 2026-12-19** — maker harness exists but L2 data is stale (frozen 2026-10-08); no live maker-fill evidence path |
| toptrader_fade (Q10) | — | **PARKED 2026-12-19** — see the Q10 section |
| wallet_markout_flow (Q13) | — | **DEAD 2026-10-07** — Phase A FAIL (rho < 0.30 every horizon); collector OFF |
| CVD / feature screens | — | strategy CLOSED (FDR verdicts); feature pipeline only, never a strategy loop |
| ORB warm-up fix | — | strategy-code change → NEEDS-CODE, human decision ("when ORB work resumes") |
| MM feasibility | — | CLOSED definitive (verdict C ×2) |

## Budget rule

≤20 runs/night. **With the K=4 window floor, a night's grid is capped at
5 cells** (5 × 4 = 20); larger grids need a preregistered `--cells`
selection in the queue entry. Ledger so far: Night 1 = 16 OK, Night 2 =
12 OK. If a family finishes early, **stop** — spare budget is not spent on
unplanned windows (post-hoc window selection is forbidden). Verdicts land
in `docs/ops/OVERNIGHT_RESEARCH_LOG.md`; the flush recheck itself belongs to
the watchdog supervisor, not this queue.
