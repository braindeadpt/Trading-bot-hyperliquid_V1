#!/usr/bin/env python3
"""Overnight experiment runner — the autoresearch loop, gated by our discipline.

Implements the runner described in ``research_program.md`` (repo root): an
agent (or cron) sweeps ONE strategy's parameter grid across ALL non-
overlapping windows of the configured research span, compares every cell
against a same-conditions baseline, applies the verdict rules (KEEP requires
majority-of-windows improvement + aggregate n>=30 + PF>1 + no catastrophic
window + paired delta rejecting the window sign-flip null at one-sided
alpha=0.10 — an exact paired per-window randomization test), and writes:

  * per-experiment JSON artifacts -> data/research/overnight_experiments/ (gitignored)
  * the append-only ledger        -> data/research/OVERNIGHT_RESEARCH_LOG.md (mounted; report on top)

Design constraints (research_program.md, hard rules):
  * sweep knobs are CLI/config-dict ONLY — no strategy-code edits, no
    settings.yaml writes, no window re-registration (config-hash invariant);
  * a family may mix DB sources across windows by returning an optional 4th
    factory element — preregistered (inclusive seam_end, db_path) specs,
    sorted ascending (see db_for_window / window_db_plan). sweep() resolves
    the plan for every window, RAISES before any backtest if a window falls
    outside the seams (no silent fallback), and records the objective
    per-window source in the session payload under "window_dbs";
  * the window split comes from ``split_windows`` (regime-router A/B pattern)
    — non-overlapping windows, chosen once per family, never per-result;
  * verdicts are drafted automatically but ADVISORY: promotion still runs
    through shadow + watchdog recheck with a human reading the dashboard.

Usage:
  # LiquidationCatcher flush-fade sweep (delay x stopout), non-overlapping 30d windows
  python scripts/research/overnight_runner.py --family flush_fade --start 2026-05-18 --end 2026-08-07

  # VWAP per-symbol z_threshold sweep (Night 2, QUEUE.md): baseline 2.5σ vs
  # 3.0σ HYPE-only vs 3.0σ everywhere
  python scripts/research/overnight_runner.py --family vwap_thresholds --start 2026-05-18 --end 2026-09-08

  # IV high/low cut sweep (Night 3, QUEUE.md). Coverage-gated reopen
  # path: --end dvol derives the span from the persisted DVOL coverage
  # and BLOCKs (exit 0) until it spans >= ~115d -> K=4 windows:
  python scripts/research/overnight_runner.py --family iv_thresholds --start dvol --end dvol --symbols BTC,ETH,SOL,HYPE
  # Fixed span form (e.g. the accumulator that already ran):
  python scripts/research/overnight_runner.py --family iv_thresholds --start 2026-06-14 --end 2026-09-08 --symbols BTC,ETH,SOL,HYPE

  # Q6 — HYPE-only VWAP refinement: nested per-symbol config dicts, DB per
  # window (research DB through the 2026-07-10 seam, live bot.db after):
  python scripts/research/overnight_runner.py --family hype_vwap_refine --start 2026-03-13 --end 2026-09-08 --symbols HYPE,BTC,ETH

  # Self-test: verdict + report logic only, canned results, no backtests:
  python scripts/research/overnight_runner.py --selftest
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# NOTE: the non-overlapping split is REUSED from the regime-router A/B
# (``split_windows``), imported lazily inside sweep() so that --selftest and
# the verdict/report unit tests never pull the backtest engine stack.

ARTIFACT_DIR = ROOT / "data" / "research" / "overnight_experiments"
# Owner 2026-12-19: the ledger writes to the MOUNTED data/research/ dir -
# docs/ops is the container image layer on bots-01 and every verdict block
# died on recreate. The repo copy stays frozen as pre-migration history; the
# first write to the new location seeds its blocks from it (see write_ledger).
LEDGER_PATH = ROOT / "data" / "research" / "OVERNIGHT_RESEARCH_LOG.md"
LEGACY_LEDGER_PATH = ROOT / "docs" / "ops" / "OVERNIGHT_RESEARCH_LOG.md"
LEDGER_HEADER = """# Overnight research ledger — append-only

One block per experiment: hypothesis, window set, baseline vs variant per
window, verdict, and the one sentence a human needs to audit the decision.
Morning report (latest session) on top. Verdicts are DRAFTED here — advisory
evidence only; promotion runs through shadow + watchdog recheck with a human
reading the dashboard (research_program.md: the agent proposes, the gates
judge, the human enforces).

**Everything that leaves QUEUE.md is discovery.** Nothing graduates to the
shadow list or to execution without its own preregistration and fresh data
(owner rule 2026-10-09).

This preamble is the reference for the loop's two contracts (queue format
and verdict schema) plus one worked example from a real session. It is
rewritten verbatim on every session by the runner — edit it in
`scripts/research/overnight_runner.py` (LEDGER_HEADER), never here.

## Queue format (`data/research/overnight_experiments/QUEUE.md`)

One entry per experiment, ordered by night. States:

- **READY** — family wired in the runner; the entry runs as-is.
- **NEEDS-WIRING** — requires a new family function (config-dict override
  surface only); goes under "queued after wiring".
- **BLOCKED** — a measured gate is not met; the entry names the reopen gate
  so future sessions check a number instead of re-arguing an idea.
- **NEEDS-CODE** — strategy-code change required; human decision only.
- **PARKED** — deliberately shelved by the owner with the reason attached;
  not READY, does not run, reopen is a human edit.
- **CLOSED** — definitive verdict on file; do not re-litigate.

Required fields per entry: **hypothesis** (one falsifiable sentence, fixed
a priori), **harness** (the exact runner command), **window set** (chosen
once per family — never per result; rigor note when a variant was selected
on any overlapping sample), **grid** (cells × windows ≤ the 20-run/night
budget), **evidence bar** (what KEEP requires here), and — when honest —
**expected verdict** (an evidence-starved session says so upfront).
Spare budget is never spent on unplanned windows.

## Verdict schema (enforced by `decide()`, restating research_program.md)

| Verdict | Condition (all must hold for KEEP) |
|---|---|
| **KEEP** | ≥2 valid windows ∧ strict majority improved ∧ aggregate n≥30 ∧ PF>1 ∧ no window worse than 2× the baseline's worst ∧ noise gate passed (exact paired per-window sign-flip test, one-sided alpha=0.10 — the unit is the window PAIR so regime correlation is preserved; p = fraction of sign patterns with sum ≥ observed; with all K windows favoring the variant p = 2^−K, so K=3 cannot clear alpha and K=4 is the practical floor; skipped with an explicit reason when per-trade PnL is unavailable) → **shadow candidate** with a named shadow path |
| **DISCARD** | catastrophic window ∨ no majority ∨ PF≤1 — including the case "improved everywhere but still loses money": less bad than the baseline is not an edge. Checked **before** the n gate: a negative result does not need n≥30 to be negative, so a small-n DISCARD is still DISCARD, never parked as INCONCLUSIVE |
| **INCONCLUSIVE** | only reached once the result is otherwise positive (majority improved ∧ PF>1 ∧ no catastrophic window): fewer than 2 valid windows (a majority of one is not multi-window evidence) ∨ n<30 ∨ noise gate failed (paired delta not beyond the window sign-flip null) — parked with the evidence bar attached. n≥30 is a **KEEP** precondition, never a DISCARD precondition |
| **BLOCKED** | no window cells survived to compare (or the experiment needs forbidden changes — program-level BLOCKED, logged, never run) |

Reasons vocabulary the runner emits: `windows improved X/Y`,
`aggregate n=` / `aggregate PF=` (gate values),
`excluded N no-evidence window(s)` (both cells n=0 — absence of data,
never scored as improvement), `catastrophic window:`, `noise gate:`
(paired sign-flip p-value, alpha, K, method; `skipped:` when data is
missing), and the SHADOW CANDIDATE line on KEEP.

Per-experiment ledger block fields: hypothesis · window span + count ·
baseline tag and aggregate (net, n, PF) · variant aggregate · per-window
delta (`n/e` marks a no-evidence window) · reasons · audit line. The JSON
artifact (same data, machine-readable, gitignored) carries per-cell
details: `total_pnl_usd`, `n_trades`, `gross_win/loss_usd`,
`trades_summary`, `trade_pnls` + `trade_symbols` (the per-window paired
noise gate and its per-symbol slices need these), `manifest`, the
`noise_gate` dict per variant (p_value, alpha, method, per-window deltas),
and `symbol_gates` per variant (the SAME paired sign-flip test restricted
to each symbol — **advisory only**: it answers "does the variant fix symbol
X specifically?" but never feeds the verdict; the cell-level gate is the
only promotion gate, and a great slice on a losing cell is a forensics
lead, not an edge).

## Worked example — Night 1, flush_fade `delay=0 stopout=OFF` (real run)

The stop-out bypass improved the baseline in **3 of 3** valid windows
(+145.77 net over the baseline, n=54) — under autoresearch's
"keep on any improvement" this is a KEEP. It is a **DISCARD**: the variant
still loses money (PF=0.306); beating a bleeding baseline is not an edge.
This is the PF gate doing the winner's-curse work, and the reason verdicts
cite numbers, not vibes:

```
### 2026-09-09 12:23 UTC — flush_fade/delay=0 stopout=OFF — DISCARD
- hypothesis: the fade needs the flush to revert; the stop-out exits on the
  same window that generated the signal — bypassing it removes the loop
- windows: 2026-08-09..2026-09-09 (4 windows of 10d, non-overlapping)
- baseline (delay=0 stopout=ON): net=-471.44 n=54 PF=0.042
- variant: net=-325.67 n=54 PF=0.306
- per-window delta: 2026-08(+61.64), 2026-08(n/e), 2026-08(+77.69), 2026-09(+6.44)
- reasons: excluded 1 no-evidence window(s) (both cells n=0 — absence of
  data, not improvement); windows improved 3/3 (majority=yes); aggregate
  n=54 (gate >=30); aggregate PF=0.306 (gate >1.0)
- audit line: verdict DRAFTED by overnight_runner — advisory; promotion
  only via shadow + watchdog recheck.
```

(The `n/e` window is the 08-19..08-28 feed gap — zero real liquidation
events, bot idle; the verdict stands on 3 windows. Sessions run after the
noise-model commit would add a `noise gate:` line here; this run predates
it, and its per-trade PnL is not stored in the artifact, so none is shown.)

---
"""


# ---------------------------------------------------------------------------
# Verdict rules (research_program.md) — pure functions so tests need no engine.
# ---------------------------------------------------------------------------

N_GATE = 30
PF_GATE = 1.0
CATASTROPHIC_MULT = 2.0

# Noise model (research_program.md "Gate discipline vs autoresearch"): a
# point delta on n≈20–80 trades is dominated by luck — the winner's curse
# at work. KEEP requires the paired aggregate delta to reject the
# window-level null at the one-sided 10% level, not merely a positive
# delta.
#
# Why paired: the windows are regimes — both sides trade the same flush
# clusters in the same minutes. The resampling unit is therefore the
# window PAIR: the variant−baseline delta of that window, computed from
# both sides' trade lists together. Window-level correlation is preserved
# BY CONSTRUCTION — a window's delta magnitude is never decomposed.
#
# The null (H0: no edge — within a pair, which side is "variant" is
# exchangeable) is the EXACT randomization (sign-flip) distribution: all
# 2^K sign patterns of the K paired deltas, enumerated when K ≤ 12 (4096
# patterns), seeded sampling beyond. The gate passes iff
#   p = P_H0(sum ≥ observed) ≤ alpha   (alpha = one-sided 10%)
# Exactness beats an interpolated percentile of a coarse discrete null:
# the floor is principled — with all-K windows favoring the variant,
# p = 2^−K, so K=3 floors at 12.5% (cannot clear 10%) and K=4 clears at
# 6.25%. Three windows can never KEEP on the noise gate; four can.
BOOTSTRAP_RESAMPLES = 2000      # sampled patterns when K > SIGNFLIP_MAX_EXACT_K
BOOTSTRAP_CI_PCTL = 90          # reported null percentile (informative)
BOOTSTRAP_SEED = 20260909       # sampling seed for K > SIGNFLIP_MAX_EXACT_K
SIGNFLIP_MAX_EXACT_K = 12       # 2^12 = 4096 patterns, enumerated exactly
NOISE_ALPHA = (100 - BOOTSTRAP_CI_PCTL) / 100.0  # one-sided 0.10


def np_percentile(values: Sequence[float], pct: int) -> float:
    """Linear-interpolated percentile (numpy's convention) without numpy."""
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    k = (len(s) - 1) * (pct / 100.0)
    f = int(k)
    c = min(f + 1, len(s) - 1)
    return float(s[f] + (s[c] - s[f]) * (k - f))


def paired_window_deltas(baseline_windows: Sequence[Dict[str, Any]],
                         variant_windows: Sequence[Dict[str, Any]],
                         ) -> Optional[List[float]]:
    """Observed per-window paired deltas (variant − baseline), by window.

    Each side's window PnL is the sum of that window's ``trade_pnls`` — the
    pair moves together, so every source of within-window correlation
    (same flush cluster, same minutes, same regime) is preserved in the
    delta. Returns ``None`` when per-trade data is MISSING on any valid
    window (legacy artifacts): the caller skips the gate rather than
    inventing numbers. A double-zero window (both sides empty — absence of
    data) is skipped as no-evidence; a one-sided empty window yields a
    delta against zero on that side (legitimate: different entry
    conditions). Error cells are skipped.
    """
    deltas: List[float] = []
    for b, v in zip(baseline_windows, variant_windows):
        if "error" in b or "error" in v:
            continue
        bp = b.get("trade_pnls")
        vp = v.get("trade_pnls")
        if not isinstance(bp, (list, tuple)) or not isinstance(vp, (list, tuple)):
            return None
        if not bp and not vp:
            continue  # double-zero window: absence of data, not evidence
        deltas.append(sum(float(x) for x in vp) - sum(float(x) for x in bp))
    return deltas


def signflip_null(
    deltas: Sequence[float], resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> Tuple[List[float], str]:
    """Null distribution of the paired sign-flip randomization test.

    * K <= SIGNFLIP_MAX_EXACT_K: all 2^K sign patterns enumerated — exact
      and fully deterministic (no RNG anywhere in the verdict).
    * K > SIGNFLIP_MAX_EXACT_K: ``resamples`` seeded random patterns —
      reproducible, resolution 1/resamples.

    Returns ``(null_aggs, method_label)``. Shared by the cell-level gate
    and the per-symbol slices so both use the SAME randomization test.
    """
    k = len(deltas)
    if k <= SIGNFLIP_MAX_EXACT_K:
        null_aggs = []
        for mask in range(1 << k):
            s = 0.0
            for i in range(k):
                s += deltas[i] if (mask >> i) & 1 else -deltas[i]
            null_aggs.append(s)
        return null_aggs, f"paired_window_signflip_exact_k{k}"
    rng = random.Random(seed)
    null_aggs = []
    for _ in range(resamples):
        s = 0.0
        for i in range(k):
            s += deltas[i] if rng.random() < 0.5 else -deltas[i]
        null_aggs.append(s)
    return null_aggs, f"paired_window_signflip_sampled_k{k}_n{resamples}"


def paired_bootstrap_noise_gate(baseline_windows: Sequence[Dict[str, Any]],
                                variant_windows: Sequence[Dict[str, Any]],
                                alpha: float = NOISE_ALPHA,
                                resamples: int = BOOTSTRAP_RESAMPLES,
                                seed: int = BOOTSTRAP_SEED) -> Dict[str, Any]:
    """Exact paired sign-flip randomization test on the window deltas.

    H0: no edge — within each window pair, which side is "variant" is
    exchangeable, so every sign pattern of the K paired deltas is equally
    likely. p-value = fraction of patterns with aggregate sum ≥ observed
    (ties count — standard randomization-test conservatism). Gate passes
    iff ``p ≤ alpha`` (one-sided 10% by default).

    * K ≤ 12: all 2^K patterns enumerated — exact and fully deterministic
      (no RNG anywhere in the verdict).
    * K > 12: ``resamples`` random sign patterns (seeded) — reproducible,
      resolution 1/resamples.

    The p-value uses the signs AND magnitudes of the paired deltas (any
    negative window raises p above 2^−K), but the floor is real: K=3
    cannot clear alpha=0.10 even with every window improved (p=0.125).

    Returns ``{"evaluated": bool, "pass": bool|None, ...}`` — ``evaluated``
    False (and ``pass`` None) when per-trade data is unavailable; the
    caller then skips the gate and the verdict says so explicitly. Never
    invents numbers.
    """
    deltas = paired_window_deltas(baseline_windows, variant_windows)
    if deltas is None:
        return {"evaluated": False, "pass": None,
                "reason": "per-trade PnL unavailable — noise gate skipped"}
    if not deltas:
        return {"evaluated": False, "pass": None,
                "reason": "no valid window pairs — noise gate skipped"}
    observed = sum(deltas)
    null_aggs, method = signflip_null(deltas, resamples=resamples, seed=seed)
    ge = sum(1 for x in null_aggs if x >= observed - 1e-9)
    p_value = ge / len(null_aggs)
    required = float(np_percentile(null_aggs, BOOTSTRAP_CI_PCTL))
    dd_gate = _paired_dd_gate(baseline_windows, variant_windows)
    return {
        "evaluated": True,
        "pass": bool(p_value <= alpha),
        "alpha": alpha,
        "p_value": round(p_value, 4),
        "dd_gate": dd_gate,
        "null_ge_observed_frac": round(p_value, 4),
        "observed_delta": round(observed, 2),
        "required_delta": round(required, 2),  # null p90 — informative
        "null_p" + str(BOOTSTRAP_CI_PCTL): round(required, 2),
        "n_windows": len(deltas),
        "per_window_deltas": [round(d, 2) for d in deltas],
        "method": method,
    }


def _max_drawdown(pnls: Sequence[float]) -> float:
    """Max peak-to-trough drawdown of the cumulative trade-PnL path."""
    peak = run = 0.0
    worst = 0.0
    for p in pnls:
        run += float(p)
        peak = max(peak, run)
        worst = max(worst, peak - run)
    return worst


def _paired_dd_gate(baseline_windows: Sequence[Dict[str, Any]],
                    variant_windows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """ADVISORY drawdown gate: same paired sign-flip on max-DD deltas.

    Per window: dd_delta = maxDD(variant) - maxDD(baseline); negative =
    variant trades with shallower dips. The sign-flip p asks whether the
    variant's DD improvement exceeds the window null — a cell that wins on
    PnL while hiding deeper drawdowns shows it here. Advisory only: it is
    reported in the artifact and the ledger reasons but never changes the
    verdict on its own.
    """
    dd_deltas: List[float] = []
    for b, v in zip(baseline_windows, variant_windows):
        if "error" in b or "error" in v:
            continue
        bp, vp = b.get("trade_pnls"), v.get("trade_pnls")
        if not isinstance(bp, (list, tuple)) or not isinstance(vp, (list, tuple)):
            continue
        if not bp and not vp:
            continue
        dd_deltas.append(_max_drawdown(vp) - _max_drawdown(bp))
    if not dd_deltas:
        return {"evaluated": False, "reason": "no paired DD windows"}
    observed = sum(dd_deltas)  # <0 means variant DD better overall
    null_aggs, method = signflip_null(dd_deltas, resamples=BOOTSTRAP_RESAMPLES,
                                    seed=BOOTSTRAP_SEED)
    # improvement = negative sum; p = P_H0(sum <= observed)
    le = sum(1 for x in null_aggs if x <= observed + 1e-9)
    return {
        "evaluated": True,
        "dd_delta_total": round(observed, 2),
        "dd_improved_windows": sum(1 for d in dd_deltas if d < 0),
        "n_windows": len(dd_deltas),
        "p_value": round(le / len(null_aggs), 4),
        "method": method,
        "note": "advisory only — deeper variant DD does not veto KEEP",
    }


def _symbol_pnl_map(c: Dict[str, Any]) -> Optional[Dict[str, List[float]]]:
    """Per-symbol PnL map of one cell — attached map, or derived from the
    parallel ``trade_pnls``/``trade_symbols`` lists. ``None`` when neither
    exists (the slice is then skipped, never invented)."""
    m = c.get("trade_pnls_by_symbol")
    if isinstance(m, dict):
        return m
    pnls = c.get("trade_pnls")
    syms = c.get("trade_symbols")
    if (not isinstance(pnls, (list, tuple))
            or not isinstance(syms, (list, tuple))
            or len(pnls) != len(syms)):
        return None
    out: Dict[str, List[float]] = {}
    for p, s in zip(pnls, syms):
        out.setdefault(str(s), []).append(float(p))
    return out


def symbol_noise_gate(
    baseline_windows: Sequence[Dict[str, Any]],
    variant_windows: Sequence[Dict[str, Any]],
    symbol: str,
    alpha: float = NOISE_ALPHA,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> Dict[str, Any]:
    """The SAME exact paired sign-flip test, restricted to one symbol.

    ADVISORY ONLY — it never feeds ``decide()``. It answers a different
    question than the cell-level gate: does the variant fix symbol X
    specifically? Deltas stay window-PAIRED (same pairing rule as the
    cell-level gate, so within-window regime correlation is preserved);
    a double-zero window for this symbol is no evidence, not improvement.
    Skipped (never invented) when either side lacks per-symbol PnL for the
    symbol (an attached ``trade_pnls_by_symbol`` map or aligned parallel
    ``trade_pnls``/``trade_symbols`` lists both work). The cell-level
    verdict remains the only promotion gate.
    """
    deltas: List[float] = []
    n_base = n_var = 0
    for bc, vc in zip(baseline_windows, variant_windows):
        if "error" in bc or "error" in vc:
            continue
        bm = _symbol_pnl_map(bc)
        vm = _symbol_pnl_map(vc)
        if bm is None or vm is None:
            return {"evaluated": False, "pass": None, "symbol": symbol,
                    "reason": "per-symbol PnL unavailable — slice skipped"}
        # A present-but-empty map means zero trades for the symbol (e.g. a
        # listing that starts mid-span) — a double-zero window is no
        # evidence (skipped), a one-sided empty is a delta against zero
        # (same rule as the cell-level gate). Missing maps entirely are
        # unavailable data (skip the slice), never zero.
        bp = [float(x) for x in bm.get(symbol, [])]
        vp = [float(x) for x in vm.get(symbol, [])]
        n_base += len(bp)
        n_var += len(vp)
        if not bp and not vp:
            continue  # double-zero window for this symbol: absence of data
        deltas.append(sum(vp) - sum(bp))
    if not deltas:
        return {"evaluated": False, "pass": None, "symbol": symbol,
                "reason": "no valid window pairs for this symbol — slice skipped"}
    observed = sum(deltas)
    null_aggs, method = signflip_null(deltas, resamples=resamples, seed=seed)
    ge = sum(1 for x in null_aggs if x >= observed - 1e-9)
    p_value = ge / len(null_aggs)
    return {
        "evaluated": True,
        "pass": bool(p_value <= alpha),
        "symbol": symbol,
        "alpha": alpha,
        "p_value": round(p_value, 4),
        "observed_delta": round(observed, 2),
        "n_baseline": n_base,
        "n_variant": n_var,
        "n_windows": len(deltas),
        "per_window_deltas": [round(d, 2) for d in deltas],
        "method": method,
        "advisory_only": True,
    }


def cell_pnl(cell: Dict[str, Any]) -> float:
    """Net PnL of one backtest cell; a failed cell scores as None (missing)."""
    if "error" in cell:
        return float("nan")
    return float(cell.get("total_pnl_usd", 0.0))


def trade_pnls_by_symbol(
    cells: Sequence[Dict[str, Any]]
) -> List[Optional[Dict[str, List[float]]]]:
    """Attach per-symbol per-trade PnL to window cells (in place, best-effort).

    Cells carry ``trade_pnls`` plus a parallel ``trade_symbols`` list (same
    order); when both are present and aligned, each cell gains
    ``trade_pnls_by_symbol = {sym: [pnl, ...]}`` for the per-symbol noise
    slices. Cells without symbols (older artifacts, minimal tests) are left
    untouched — the slice is then skipped downstream instead of inventing
    data. Returns the per-cell maps (None where unavailable).
    """
    out: List[Optional[Dict[str, List[float]]]] = []
    for c in cells:
        if "error" in c:
            out.append(None)
            continue
        pnls = c.get("trade_pnls")
        syms = c.get("trade_symbols")
        if (not isinstance(pnls, (list, tuple))
                or not isinstance(syms, (list, tuple))
                or len(pnls) != len(syms)):
            out.append(None)
            continue
        m: Dict[str, List[float]] = {}
        for p, s in zip(pnls, syms):
            m.setdefault(str(s), []).append(float(p))
        c["trade_pnls_by_symbol"] = m
        out.append(m)
    return out


def delta_per_window(baseline: Sequence[Dict[str, Any]],
                     variant: Sequence[Dict[str, Any]]) -> List[Optional[float]]:
    """Per-window PnL delta (variant − baseline), matched by order.

    ``None`` (no delta invented) when either cell failed OR when both cells
    have zero trades — a no-trade window is the absence of evidence, not a
    0.0 "improvement", and must not count toward the majority.
    """
    out: List[Optional[float]] = []
    for b, v in zip(baseline, variant):
        if "error" in b or "error" in v:
            out.append(None)
            continue
        if int(b.get("n_trades", 0)) == 0 and int(v.get("n_trades", 0)) == 0:
            out.append(None)
            continue
        out.append(round(float(v.get("total_pnl_usd", 0.0))
                         - float(b.get("total_pnl_usd", 0.0)), 2))
    return out


def aggregate(cells: Sequence[Dict[str, Any]]) -> Dict[str, float]:
    """Aggregate PnL / n / PF over window cells (failed cells excluded)."""
    ok = [c for c in cells if "error" not in c]
    pnl = sum(float(c.get("total_pnl_usd", 0.0)) for c in ok)
    n = sum(int(c.get("n_trades", 0)) for c in ok)
    gw = sum(float(c.get("gross_win_usd", 0.0)) for c in ok)
    gl = sum(float(c.get("gross_loss_usd", 0.0)) for c in ok)
    return {"pnl": round(pnl, 2), "n": n,
            "pf": round(gw / gl, 3) if gl > 0 else (float("inf") if gw > 0 else 0.0)}


def decide(baseline_windows: Sequence[Dict[str, Any]],
           variant_windows: Sequence[Dict[str, Any]],
           noise_model: bool = False,
           alpha: float = NOISE_ALPHA) -> Tuple[str, List[str]]:
    """Apply the research_program.md verdict rules to a window-set result.

    Returns ``(verdict, reasons)`` with verdict in
    KEEP / DISCARD / INCONCLUSIVE / BLOCKED.

    KEEP requires ALL of:
      * at least 2 non-failed windows (a majority of one is not
        multi-window evidence),
      * strict majority of non-failed windows improved (delta > 0),
      * aggregate n >= 30,
      * aggregate PF > 1,
      * no window degrades worse than CATASTROPHIC_MULT x the baseline's
        own worst window loss (the "no catastrophic window" rule).

    Ordering principle: ``n >= N_GATE`` is a precondition for KEEP, never a
    precondition for DISCARD. A negative result (catastrophic window, no
    majority, PF <= PF_GATE) does not need a large n to be negative — a
    small n undermines a *positive* claim, not a negative one. So the
    DISCARD checks (catastrophic / majority / PF) run BEFORE the n and
    window-count gates; only once a result clears those does insufficient
    n or window count park it as INCONCLUSIVE instead of promoting it.

    ``noise_model=True`` (research_program.md: KEEP must reject the
    paired window-level null, not just print a positive delta) adds one
    more KEEP condition: the exact paired sign-flip randomization test on
    the window deltas must reject H0 at the one-sided 10% level. Only
    surviving-cell verdicts can demote to INCONCLUSIVE with "noise" in
    the reason, so legacy results (no per-trade data) keep their
    historical verdicts.
    """
    deltas = delta_per_window(baseline_windows, variant_windows)
    reasons: List[str] = []
    valid = [d for d in deltas if d is not None]
    no_evidence = len(deltas) - len(valid)
    if not valid:
        return "BLOCKED", ["all window cells failed — nothing to compare"]
    if no_evidence:
        reasons.append(
            f"excluded {no_evidence} no-evidence window(s) "
            "(both cells n=0 — absence of data, not improvement)"
        )

    agg_b = aggregate(baseline_windows)
    agg_v = aggregate(variant_windows)

    improved = sum(1 for d in valid if d > 0)
    majority = improved > len(valid) / 2.0
    reasons.append(
        f"windows improved {improved}/{len(valid)} "
        f"(majority={'yes' if majority else 'no'})"
    )
    reasons.append(f"aggregate n={agg_v['n']} (gate >={N_GATE})")
    reasons.append(f"aggregate PF={agg_v['pf']} (gate >{PF_GATE})")

    # Catastrophic-window rule: worst variant window must not be more than
    # 2x worse than the baseline's own worst window.
    base_losses = [-cell_pnl(c) for c in baseline_windows if "error" not in c and cell_pnl(c) < 0]
    worst_base_loss = max(base_losses) if base_losses else 0.0
    worst_variant_loss = min([cell_pnl(c) for c in variant_windows if "error" not in c])
    catastrophic = (
        worst_variant_loss < 0 and worst_base_loss == 0.0
    ) or (
        worst_base_loss > 0 and worst_variant_loss < -CATASTROPHIC_MULT * worst_base_loss
    )
    if catastrophic:
        reasons.append(
            f"catastrophic window: worst variant {worst_variant_loss:.2f} vs "
            f"baseline worst {-worst_base_loss:.2f} (>{CATASTROPHIC_MULT}x)"
        )

    # Negative-result checks first: none of these need a large n to hold.
    if catastrophic:
        return "DISCARD", reasons
    if not majority or agg_v["pf"] <= PF_GATE:
        return "DISCARD", reasons

    # Only a result that is otherwise positive can be parked as
    # INCONCLUSIVE for insufficient evidence — never a negative one.
    if len(valid) < 2:
        return "INCONCLUSIVE", reasons + [
            f"only {len(valid)} valid window survived — a majority of one is "
            "not multi-window evidence"
        ]
    if agg_v["n"] < N_GATE:
        return "INCONCLUSIVE", reasons + [
            "n<30 — park with evidence bar attached (IV-gate n=13 precedent)"
        ]

    if noise_model:
        ng = paired_bootstrap_noise_gate(baseline_windows, variant_windows,
                                         alpha=alpha)
        if ng["evaluated"]:
            reasons.append(
                f"noise gate: paired sign-flip p={ng['p_value']} "
                f"(alpha={ng['alpha']}, K={ng['n_windows']} windows, "
                f"{ng['method']}) — "
                + ("passed" if ng["pass"] else "NOT passed")
            )
            dd = ng.get("dd_gate") or {}
            if dd.get("evaluated"):
                reasons.append(
                    f"dd guard (advisory): ΔDD={dd['dd_delta_total']:+} "
                    f"across {dd['n_windows']} windows "
                    f"({dd['dd_improved_windows']} shallower, "
                    f"p={dd['p_value']})"
                )
            if not ng["pass"]:
                return "INCONCLUSIVE", reasons + [
                    "noise: paired delta not beyond the window sign-flip "
                    "null — accumulate windows or re-test out-of-sample"
                ]
        else:
            reasons.append(f"noise gate skipped: {ng['reason']}")
    return "KEEP", reasons + [
        "becomes a SHADOW CANDIDATE — name the shadow path + watchdog recheck; never a direct promotion"
    ]


# ---------------------------------------------------------------------------
# Families — each returns (grid_tags, run_one) over the shared window runner.
# ---------------------------------------------------------------------------

FLUSH_FADE_GRID: Tuple[Tuple[int, bool], ...] = (
    (0, True),    # baseline: the loop (flush -> stop-out next minute)
    (0, False),   # stop-out bypass only
    (1, False),   # bypass + 1-min confirmation delay
    (5, False),   # bypass + 5-min delay
    (10, False),  # bypass + 10-min delay
    (10, True),   # delay only, stop-out still on
)


def flush_fade_family() -> Tuple[List[str], Callable[..., Dict[str, Any]], Callable[..., Any]]:
    """Wire the flush-fade family to the existing LiquidationCatcher harness.

    Imports inside this function so ``--selftest`` never pulls torch-heavy
    modules (the backtest engine imports the full stack).
    """
    from scripts.research.backtest_liquidation_catcher_real import (  # noqa: E402
        _prepare_db, run_cell,
    )
    from src.utils.config import load_config  # noqa: E402

    cfg = load_config(str(ROOT / "config" / "settings.yaml"))

    def run_one(start: str, end: str, symbols: List[str],
                delay_min: int, stopout_on: bool) -> Dict[str, Any]:
        s_ms = int(datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
        e_ms = int(datetime.strptime(end, "%Y-%m-%d").replace(
            hour=23, minute=59, second=59, microsecond=999000,
            tzinfo=timezone.utc).timestamp() * 1000)
        bt_db = _prepare_db(cfg, symbols, s_ms, e_ms)
        return run_cell(cfg, bt_db, symbols, s_ms, e_ms,
                        delay_min=delay_min, stopout_on=stopout_on, verbose=False)

    tags = [f"delay={d} stopout={'ON' if s else 'OFF'}" for d, s in FLUSH_FADE_GRID]
    return tags, run_one, cfg


# NOTE: the FAMILIES registry lives in ONE place, further below, once every
# family function is defined — see the comment there and
# tests/test_overnight_runner.py::test_families_defined_exactly_once.


# ---------------------------------------------------------------------------
# Family: vwap_thresholds — per-symbol VWAP z_threshold sweep (Night 2).
#
# QUEUE.md preregistration: a single 2.5σ threshold treats BTC and HYPE as
# the same animal; HYPE trades later (data from 06-19 only) and thinner, so
# its fade plausibly needs a wider band. Grid: production 2.5σ everywhere
# (baseline) vs 3.0σ HYPE-only vs 3.0σ everywhere. Override surface is a
# config-dict on top of the production strategy.vwap_deviation section —
# NOTHING else moves (session filter, exits, confidence all as production).
# ---------------------------------------------------------------------------

VWAP_THRESHOLDS_GRID: Tuple[Dict[str, float], ...] = (
    {},            # baseline: production z_threshold everywhere
    {"HYPE": 3.0}, # 3.0σ HYPE-only
    {"*": 3.0},    # 3.0σ everywhere
)


def resolve_z(overrides: Dict[str, float], symbol: str, base_z: float) -> float:
    """Per-symbol z_threshold: explicit symbol wins, then ``*``, then base."""
    if symbol in overrides:
        return float(overrides[symbol])
    if "*" in overrides:
        return float(overrides["*"])
    return float(base_z)


def vwap_thresholds_family() -> Tuple[List[str], Callable[..., Dict[str, Any]], Callable[..., Any]]:
    """Wire the vwap_thresholds family to the vwap trend-vs-fade harness.

    Reuses that harness's ``light_replay`` (15m confirm bars, 1h VWAP, tier-0
    fee model: commission + slippage per side) — the same engine that produced
    the session-filter winners. Each symbol is replayed separately (the
    strategy carries one z_threshold per instance), each with the configured
    initial capital — the SAME convention for baseline and variants, so the
    comparison stays internally consistent; cross-symbol capital sharing is
    out of scope for the sweep. ``require_oir_confirm`` is disabled exactly as
    the harness's own fade path does (light replay has no OIR feed).

    Imports inside this function so ``--selftest`` never pulls the strategies.
    """
    from scripts.research.backtest_vwap_trend_vs_fade import light_replay  # noqa: E402
    from src.data.database import Database  # noqa: E402
    from src.strategies.vwap_deviation import VWAPDeviation  # noqa: E402
    from src.utils.config import load_config  # noqa: E402

    cfg = load_config(str(ROOT / "config" / "settings.yaml"))
    fade_section = dict(cfg.get("strategy.vwap_deviation", {}) or {})
    base_z = float(fade_section.get("z_threshold", 2.5))
    db = Database(str(cfg.get("database.path", "data/live/bot.db")), read_only=True)
    initial_capital = float(
        cfg.get("backtest.initial_capital", cfg.get("risk.initial_capital", 10_000.0))
    )
    commission_pct = float(cfg.get("backtest.commission_pct", 0.04))
    slippage_bps = float(cfg.get("backtest.slippage_bps", 2.0))

    def tag_for(ov: Dict[str, float]) -> str:
        if not ov:
            return f"z={base_z} (baseline)"
        if "*" in ov:
            return f"z={ov['*']} all"
        rest = ",".join(f"{k}:{v}" for k, v in sorted(ov.items()))
        return f"z={base_z}+{rest}"

    def run_one(start: str, end: str, symbols: List[str],
                z_overrides: Dict[str, float]) -> Dict[str, Any]:
        s_ms = int(datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
        e_ms = int(datetime.strptime(end, "%Y-%m-%d").replace(
            hour=23, minute=59, second=59, microsecond=999000,
            tzinfo=timezone.utc).timestamp() * 1000)
        trades_all: List[Dict[str, Any]] = []
        per_symbol: Dict[str, Dict[str, Any]] = {}
        try:
            for sym in symbols:
                z = resolve_z(z_overrides, sym, base_z)
                section = dict(fade_section)
                section["z_threshold"] = z
                section["enabled"] = True
                section["require_oir_confirm"] = False
                strategy = VWAPDeviation(section)
                res = light_replay(
                    db, strategy, [sym], s_ms, e_ms,
                    bar_tf="15m",
                    initial_capital=initial_capital,
                    commission_pct=commission_pct,
                    slippage_bps=slippage_bps,
                    intrabar_tf="1m",
                )
                trs = list(res.get("trades", []) or [])
                for t in trs:
                    t["z_threshold"] = z
                    t["trade_symbol"] = sym
                trades_all.extend(trs)
                per_symbol[sym] = {
                    "z_threshold": z,
                    "n_trades": len(trs),
                    "total_pnl_usd": round(sum(float(t.get("pnl_usd", 0.0)) for t in trs), 2),
                }
        except Exception as exc:  # noqa: BLE001 — a failed cell must not kill the sweep
            return {"error": f"{type(exc).__name__}: {exc}", "z_overrides": dict(z_overrides)}

        pnls = [float(t.get("pnl_usd", 0.0)) for t in trades_all]
        exits: Dict[str, Dict[str, float]] = {}
        for t in trades_all:
            r = str(t.get("exit_reason") or "unknown")
            exits.setdefault(r, {"n": 0, "pnl_usd": 0.0})
            exits[r]["n"] += 1
            exits[r]["pnl_usd"] += float(t.get("pnl_usd", 0.0))
        return {
            "z_overrides": dict(z_overrides),
            "n_trades": len(pnls),
            "total_pnl_usd": round(sum(pnls), 2),
            "gross_win_usd": round(sum(p for p in pnls if p > 0), 2),
            "gross_loss_usd": round(abs(sum(p for p in pnls if p < 0)), 2),
            "trade_pnls": [round(p, 2) for p in pnls],
            "trade_symbols": [str(t.get("trade_symbol") or t.get("symbol") or "")
                              for t in trades_all],
            "trades_summary": {
                k: {"n": int(v["n"]), "pnl_usd": round(v["pnl_usd"], 2)}
                for k, v in sorted(exits.items())
            },
            "trades": trades_all,
            "per_symbol": per_symbol,
            "cost_model": {"commission_pct": commission_pct, "slippage_bps": slippage_bps},
            "sizing_convention": "per-symbol isolated capital (same for baseline and variants)",
        }

    tags = [tag_for(ov) for ov in VWAP_THRESHOLDS_GRID]
    return tags, run_one, cfg


# ---------------------------------------------------------------------------
# Generic per-window DB plans (the "one source per window" rule).
#
# A family may mix DB sources across its preregistered windows by returning
# an optional 4th element from its factory: a sequence of (inclusive
# seam_end, db_path) specs, sorted ascending by seam date. sweep() resolves
# the plan for EVERY window and records it in the session payload
# (window_dbs) — the objective audit trail for "never mixed mid-window",
# independent of the prose in QUEUE.md.
#
# The resolver NEVER infers a source: a window that no seam covers is a
# planning error — sweep() raises before any backtest runs, it never falls
# back silently to another DB. (Same philosophy as the iv family hard-
# failing on missing DVOL coverage: silence fabricates evidence.)
# ---------------------------------------------------------------------------

WindowDBSpec = Tuple[str, str]  # (inclusive seam_end "YYYY-MM-DD", db_path)


def db_for_window(db_specs: Sequence[WindowDBSpec], w_end: str) -> Optional[str]:
    """First spec whose inclusive seam covers w_end, else None.

    Specs are evaluated in order, so they must be sorted ascending by seam
    date. None means no preregistered seam covers the window — a planning
    error for the sweep, never a silent fallback to a different source.
    """
    for seam, _path in db_specs:
        if w_end <= seam:
            return _path
    return None


def window_db_plan(db_specs: Sequence[WindowDBSpec],
                   windows: Sequence[Tuple[str, str]]) -> List[Dict[str, str]]:
    """Resolve every (start, end) window to its DB path — the objective
    per-window source record for the artifact/ledger."""
    return [{"start": s, "end": e, "db_path": db_for_window(db_specs, e)}
            for s, e in windows]


# ---------------------------------------------------------------------------
# Family: hype_vwap_refine — HYPE-only VWAP refinement (Q6, §1.3 phase 2).
#
# QUEUE.md preregistration: the Night-2 forensics showed HYPE's thin book
# bleeding on flush-driven entries; this family tests whether a stricter
# HYPE-only entry filter fixes it WITHOUT touching BTC/ETH. The grid is a
# NESTED per-symbol config dict — {"HYPE": {"z_threshold": 3.5}} means
# "HYPE trades use z=3.5, every other symbol keeps production config" (no
# '*' wildcard in this family): BTC/ETH are the untouched control in every
# cell, not a variant surface.
#
# Per-window DB contract (the "one source per window" rule): the E: research
# DB ends exactly 2026-07-10 (HYPE 15m+1h ~100% coverage from 2026-01-11),
# so windows ending on/before HYPE_VWAP_SEAM_DATE read the research DB and
# the later windows read the live bot.db. The seam is preregistered in
# QUEUE.md — never mixed mid-window.
# ---------------------------------------------------------------------------

HYPE_VWAP_SEAM_DATE = "2026-07-10"  # research DB ends exactly here; W4 seals the seam
HYPE_WINDOW_SPAN_END = "2026-09-08"  # end of the preregistered Q6 window set; live DB seam

HYPE_VWAP_REFINE_GRID: Tuple[Dict[str, Dict[str, float]], ...] = (
    {},                                 # baseline: production everywhere (z=2.5, surge=1.5)
    {"HYPE": {"z_threshold": 3.5}},     # +1σ HYPE-only entry filter
    {"HYPE": {"z_threshold": 4.0}},     # +1.5σ HYPE-only entry filter
    {"HYPE": {"volume_surge": 2.0}},    # surge confirm 2.0x HYPE-only (z stays 2.5)
)


def resolve_symbol_overrides(section: Dict[str, Any],
                             overrides: Dict[str, Dict[str, float]],
                             symbol: str) -> Dict[str, Any]:
    """Merge a nested per-symbol config dict into a strategy section.

    Only the named symbol's keys move; every other symbol keeps the section
    untouched (explicit-symbol precedence — no '*' wildcard in this family,
    so a variant can never leak onto the BTC/ETH control).
    """
    out = dict(section)
    for k, v in (overrides.get(symbol) or {}).items():
        out[k] = v
    return out


def hype_vwap_refine_family() -> Tuple[List[str], Callable[..., Dict[str, Any]],
                                       Callable[..., Any], Sequence[WindowDBSpec]]:
    """Wire the Q6 HYPE-only VWAP refinement to the same light_replay harness.

    Nested per-symbol config dicts, per-window DB selection via the generic
    seam resolver (db_specs returned as the factory's 4th element — sweep()
    validates that every window resolves and records the plan), same fee
    model and per-symbol isolated-capital sizing convention as
    ``vwap_thresholds`` so the comparison stays internally consistent.
    ``require_oir_confirm`` disabled exactly as the harness's own fade path
    does (light replay has no OIR feed).

    Imports inside this function so ``--selftest`` never pulls the strategies.
    """
    from scripts.research.backtest_vwap_trend_vs_fade import light_replay  # noqa: E402
    from src.data.database import Database  # noqa: E402
    from src.strategies.vwap_deviation import VWAPDeviation  # noqa: E402
    from src.utils.config import load_config  # noqa: E402

    cfg = load_config(str(ROOT / "config" / "settings.yaml"))
    fade_section = dict(cfg.get("strategy.vwap_deviation", {}) or {})
    research_path = str(cfg.get("research.database.path", ""))
    live_path = str(cfg.get("database.path", "data/live/bot.db"))
    initial_capital = float(
        cfg.get("backtest.initial_capital", cfg.get("risk.initial_capital", 10_000.0))
    )
    commission_pct = float(cfg.get("backtest.commission_pct", 0.04))
    slippage_bps = float(cfg.get("backtest.slippage_bps", 2.0))
    # Preregistered one-source-per-window plan (QUEUE.md Q6): the research
    # DB through its 2026-07-10 end, the live bot.db through the end of the
    # window set. Seam-inclusive, sorted ascending, cover EVERY planned
    # window — sweep() raises if a window falls outside the plan.
    db_specs: Sequence[WindowDBSpec] = (
        (HYPE_VWAP_SEAM_DATE, research_path),
        (HYPE_WINDOW_SPAN_END, live_path),
    )

    def tag_for(ov: Dict[str, Dict[str, float]]) -> str:
        if not ov:
            return "baseline (production 2.5σ)"
        sym, kv = next(iter(sorted(ov.items())))
        inner = ",".join(f"{k}={v}" for k, v in sorted(kv.items()))
        return f"{sym} {inner}"

    def run_one(start: str, end: str, symbols: List[str],
                overrides: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
        s_ms = int(datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
        e_ms = int(datetime.strptime(end, "%Y-%m-%d").replace(
            hour=23, minute=59, second=59, microsecond=999000,
            tzinfo=timezone.utc).timestamp() * 1000)
        db_path = db_for_window(db_specs, end)
        if not db_path:
            return {"error": f"no preregistered DB seam covers window ending {end}",
                    "overrides": dict(overrides)}
        try:
            db = Database(db_path, read_only=True)
            trades_all: List[Dict[str, Any]] = []
            per_symbol: Dict[str, Dict[str, Any]] = {}
            for sym in symbols:
                section = resolve_symbol_overrides(fade_section, overrides, sym)
                section["enabled"] = True
                section["require_oir_confirm"] = False
                strategy = VWAPDeviation(section)
                res = light_replay(
                    db, strategy, [sym], s_ms, e_ms,
                    bar_tf="15m",
                    initial_capital=initial_capital,
                    commission_pct=commission_pct,
                    slippage_bps=slippage_bps,
                    intrabar_tf="1m",
                )
                trs = list(res.get("trades", []) or [])
                for t in trs:
                    t["trade_symbol"] = sym
                    t["_overrides"] = dict(overrides.get(sym) or {})
                trades_all.extend(trs)
                per_symbol[sym] = {
                    "n_trades": len(trs),
                    "total_pnl_usd": round(sum(float(t.get("pnl_usd", 0.0)) for t in trs), 2),
                }
        except Exception as exc:  # noqa: BLE001 — a failed cell must not kill the sweep
            return {"error": f"{type(exc).__name__}: {exc}", "overrides": dict(overrides)}

        pnls = [float(t.get("pnl_usd", 0.0)) for t in trades_all]
        exits: Dict[str, Dict[str, float]] = {}
        for t in trades_all:
            r = str(t.get("exit_reason") or "unknown")
            exits.setdefault(r, {"n": 0, "pnl_usd": 0.0})
            exits[r]["n"] += 1
            exits[r]["pnl_usd"] += float(t.get("pnl_usd", 0.0))
        return {
            "overrides": dict(overrides),
            "n_trades": len(pnls),
            "total_pnl_usd": round(sum(pnls), 2),
            "gross_win_usd": round(sum(p for p in pnls if p > 0), 2),
            "gross_loss_usd": round(abs(sum(p for p in pnls if p < 0)), 2),
            "trade_pnls": [round(p, 2) for p in pnls],
            "trade_symbols": [str(t.get("trade_symbol") or t.get("symbol") or "")
                              for t in trades_all],
            "trades_summary": {
                k: {"n": int(v["n"]), "pnl_usd": round(v["pnl_usd"], 2)}
                for k, v in sorted(exits.items())
            },
            "trades": trades_all,
            "per_symbol": per_symbol,
            "db_source": "research" if db_path == research_path else "live",
            "db_path": db_path,
            "cost_model": {"commission_pct": commission_pct, "slippage_bps": slippage_bps},
            "sizing_convention": "per-symbol isolated capital (same for baseline and variants)",
        }

    tags = [tag_for(ov) for ov in HYPE_VWAP_REFINE_GRID]
    return tags, run_one, cfg, db_specs


# ---------------------------------------------------------------------------
# Shared VWAP-fade harness for the Q4/Q5/Q7 families.
#
# All three families replay the production VWAPDeviation through the same
# light_replay (15m confirm bars, 1h VWAP, tier-0 fees, per-symbol isolated
# capital — identical conventions to vwap_thresholds/hype_vwap_refine so
# cells stay comparable). The ONLY allowed surface is a config-dict override
# on strategy.vwap_deviation plus an optional harness-local entry gate —
# gate classes below are research code living in this file, never in src/.
# ---------------------------------------------------------------------------

import bisect  # noqa: E402  (module-level: _OirLiqGate snapshot lookup)
import collections  # noqa: E402  (module-level: gates use deque)
import sqlite3  # noqa: E402  (module-level: _OirLiqGate reads l2/liq DBs)


def _vwap_fade_run_one(fade_section: Dict[str, Any], db_path: str,
                       symbols: List[str], s_ms: int, e_ms: int,
                       initial_capital: float, commission_pct: float,
                       slippage_bps: float, overrides: Dict[str, Any],
                       gate_kind: Optional[str] = None) -> Dict[str, Any]:
    """One VWAP-fade cell: production section + flat overrides + optional gate.

    ``gate_kind`` is None or one of the _ExhaustionGate/_DecelGate kinds.
    Errors return an ``{"error": ...}`` payload — a failed cell must not
    kill the sweep (same convention as the other families).
    """
    from scripts.research.backtest_vwap_trend_vs_fade import light_replay  # noqa: E402
    from src.data.database import Database  # noqa: E402
    from src.strategies.vwap_deviation import VWAPDeviation  # noqa: E402

    def make(sym: str) -> Any:
        section = dict(fade_section)
        section.update(overrides)
        # harness-only override keys (prefixed _) never reach the strategy
        decel_thr = float(section.pop("_decel_thr", section.get("z_threshold", 2.5)))
        section["enabled"] = True
        section["require_oir_confirm"] = False
        strat = VWAPDeviation(section)
        if isinstance(gate_kind, dict) and gate_kind.get("kind") == "oir_liq":
            return _VWAPEntryVeto(strat, _OirLiqGate(gate_kind))
        if gate_kind in ("decay", "below_mean"):
            return _VWAPEntryVeto(strat, _ExhaustionGate(gate_kind))
        if gate_kind and gate_kind.startswith("retrace_"):
            gate = _DecelGate(retrace=float(gate_kind.split("_", 1)[1]))
            gate.set_threshold(decel_thr)
            return _VWAPEntryVeto(strat, gate)
        if gate_kind == "counter_close":
            gate = _DecelGate(retrace=None)
            gate.set_threshold(decel_thr)
            return _VWAPEntryVeto(strat, gate)
        return strat

    try:
        db = Database(db_path, read_only=True)
        trades_all: List[Dict[str, Any]] = []
        per_symbol: Dict[str, Dict[str, Any]] = {}
        for sym in symbols:
            strategy = make(sym)
            res = light_replay(
                db, strategy, [sym], s_ms, e_ms,
                bar_tf="15m",
                initial_capital=initial_capital,
                commission_pct=commission_pct,
                slippage_bps=slippage_bps,
                    intrabar_tf="1m",
            )
            trs = list(res.get("trades", []) or [])
            for t in trs:
                t["trade_symbol"] = sym
            trades_all.extend(trs)
            per_symbol[sym] = {
                "n_trades": len(trs),
                "total_pnl_usd": round(sum(float(t.get("pnl_usd", 0.0)) for t in trs), 2),
            }
    except Exception as exc:  # noqa: BLE001 — a failed cell must not kill the sweep
        return {"error": f"{type(exc).__name__}: {exc}", "overrides": dict(overrides)}

    pnls = [float(t.get("pnl_usd", 0.0)) for t in trades_all]
    exits: Dict[str, Dict[str, float]] = {}
    for t in trades_all:
        r = str(t.get("exit_reason") or "unknown")
        exits.setdefault(r, {"n": 0, "pnl_usd": 0.0})
        exits[r]["n"] += 1
        exits[r]["pnl_usd"] += float(t.get("pnl_usd", 0.0))
    return {
        "overrides": dict(overrides),
        "gate": gate_kind,
        "n_trades": len(pnls),
        "total_pnl_usd": round(sum(pnls), 2),
        "gross_win_usd": round(sum(p for p in pnls if p > 0), 2),
        "gross_loss_usd": round(abs(sum(p for p in pnls if p < 0)), 2),
        "trade_pnls": [round(p, 2) for p in pnls],
        "trade_symbols": [str(t.get("trade_symbol") or t.get("symbol") or "")
                          for t in trades_all],
        "trades_summary": {
            k: {"n": int(v["n"]), "pnl_usd": round(v["pnl_usd"], 2)}
            for k, v in sorted(exits.items())
        },
        "trades": trades_all,
        "per_symbol": per_symbol,
        "db_path": db_path,
        "cost_model": {"commission_pct": commission_pct, "slippage_bps": slippage_bps},
        "sizing_convention": "per-symbol isolated capital (same for baseline and variants)",
    }


class _VWAPEntryVeto:
    """Harness-local entry gate (research only — never shipped to src/).

    Delegates to a production VWAPDeviation. ``gate.update(event)`` runs on
    EVERY bar so the gate's state sees the full tape; ``gate.allow(event,
    sig)`` decides whether an inner Signal is allowed. Vetoed signals are
    skipped — the inner strategy may re-fire on a later bar once its own
    throttle clears, which is exactly the "wait for confirmation" semantic
    the Q4/Q5 hypotheses describe.
    """

    def __init__(self, inner: Any, gate: Any) -> None:
        self._inner = inner
        self._gate = gate

    @property
    def name(self) -> str:
        return self._inner.name

    def on_data(self, event: Any) -> Any:
        self._gate.update(event)
        sig = self._inner.on_data(event)
        if sig is None:
            return None
        return sig if self._gate.allow(event, sig) else None

    def on_position(self, position: Any, event: Any) -> Any:
        return self._inner.on_position(position, event)


class _ExhaustionGate:
    """Q4 volume-exhaustion veto (§1.2): fade entries want the aggressor
    side's volume DYING, not the production 1.5x surge confirmation.

    Aggressor for a fade-LONG = sell_volume (sellers pushed price below
    VWAP); for a fade-SHORT = buy_volume. Modes, both fixed a priori:
      - "decay":       current-bar aggressor < previous bar's aggressor
      - "below_mean":  current-bar aggressor < its own 24-bar rolling mean
    Missing buy/sell volume vetoes the entry — silence is no-evidence, never
    a silent pass.
    """

    def __init__(self, mode: str, lookback: int = 24) -> None:
        self._mode = mode
        self._lookback = lookback
        self._bars: Dict[str, collections.deque] = {}

    def update(self, event: Any) -> None:
        bar = getattr(event, "candle_15m", None)
        if bar is None:
            return
        dq = self._bars.setdefault(
            event.symbol, collections.deque(maxlen=self._lookback + 1))
        if not dq or dq[-1].timestamp_ms != bar.timestamp_ms:
            dq.append(bar)

    def _agg(self, bar: Any, side: str) -> Optional[float]:
        if bar is None:
            return None
        v = bar.sell_volume if side == "long" else bar.buy_volume
        return float(v) if v is not None else None

    def allow(self, event: Any, sig: Any) -> bool:
        dq = self._bars.get(event.symbol)
        if not dq or len(dq) < 2:
            return False
        cur, prev = dq[-1], dq[-2]
        agg = self._agg(cur, sig.side)
        if agg is None:
            return False
        if self._mode == "decay":
            prev_agg = self._agg(prev, sig.side)
            return prev_agg is not None and agg < prev_agg
        # below_mean: current aggressor below its own rolling mean over the
        # previous `lookback` bars (current bar excluded — it IS the move).
        hist = [self._agg(b, sig.side) for b in list(dq)[:-1][-self._lookback:]]
        hist = [h for h in hist if h is not None]
        return bool(hist) and agg < sum(hist) / len(hist)


class _DecelGate:
    """Q5 deceleration veto (§1.1): don't enter mid-impulse.

    Tracks its own 1h candle deque and recomputes the same
    calculate_vwap_zscore the strategy uses, maintaining the running |z|
    extreme of the current excursion (|z| >= entry threshold; resets when
    |z| falls back below it). Modes, fixed a priori:
      - retrace:       allow only once |z| <= extreme - retrace_sigma
      - counter_close: allow only when the signal bar closed AGAINST the
                       move (long: close>open, short: close<open)
    """

    def __init__(self, retrace: Optional[float]) -> None:
        self._retrace = retrace
        self._c1h: Dict[str, collections.deque] = {}
        self._extreme: Dict[str, float] = {}

    def update(self, event: Any) -> None:
        c = getattr(event, "candle_1h", None)
        dq = self._c1h.setdefault(
            event.symbol, collections.deque(maxlen=200))
        if c is not None and (not dq or dq[-1].timestamp_ms != c.timestamp_ms):
            dq.append(c)
        if len(dq) < 24:
            return
        from src.strategies.indicators import calculate_vwap_zscore  # noqa: E402
        _vwap, _sd, z = calculate_vwap_zscore(list(dq), event.price, lookback=24)
        if z is None:
            return
        az = abs(z)
        thr = float(getattr(self, "_thr", 2.5))
        if az >= thr:
            self._extreme[event.symbol] = max(self._extreme.get(event.symbol, 0.0), az)
        else:
            self._extreme[event.symbol] = 0.0

    def set_threshold(self, thr: float) -> None:
        self._thr = float(thr)

    def allow(self, event: Any, sig: Any) -> bool:
        if self._retrace is None:
            bar = getattr(event, "candle_15m", None)
            if bar is None:
                return False
            return (bar.close > bar.open) if sig.side == "long" else (bar.close < bar.open)
        extreme = self._extreme.get(event.symbol, 0.0)
        if extreme <= 0.0:
            return False
        # sig.metadata["zscore"] is the inner strategy's own reading — same
        # series the gate tracks, so use it directly for the retrace test.
        z_now = float((sig.metadata or {}).get("zscore", 0.0))
        return abs(z_now) <= extreme - self._retrace


class _OirLiqGate:
    """Q14 book-pressure + liquidation-cascade veto (research only).

    The light replay builds MarketEvents from candles only — no L2 feed —
    so this gate consults the persisted stores directly by timestamp:
    ``l2_snapshots`` (research DB: oir per symbol, ~1/min cadence) and
    ``liquidation_events`` (live bot.db: notional per liquidated side).

    Legs (spec dict keys — every configured leg must pass):
      - oir_mode="move": production-confirm semantics. Fade-SHORT allowed
        only when oir >= +thr (book still bid-heavy, i.e. buyers still
        pushing the pump we fade); fade-LONG only when oir <= -thr.
      - oir_mode="fade": the literature hypothesis — enter only when the
        book has STOPPED pushing the deviation: short requires
        oir <= -thr, long requires oir >= +thr.
      - liq_veto_usd: veto when liquidations ALIGNED with the deviation
        exceed the threshold in the trailing liq_lookback_min minutes.
        Aligned for a short fade = "short" positions liquidated (forced
        buys fueling the pump); for a long fade = "long" liquidations.

    Missing data vetoes the entry — no-evidence is never a silent pass.
    """

    _MAX_OIR_AGE_MS = 10 * 60 * 1000  # snapshot staleness bound

    def __init__(self, spec: Dict[str, Any]) -> None:
        self._mode = spec.get("oir_mode")               # 'move' | 'fade' | None
        self._thr = float(spec.get("oir_thr") or 0.0)
        self._liq_veto = spec.get("liq_veto_usd")       # None -> leg off
        self._liq_min = int(spec.get("liq_lookback_min", 15))
        self._s_ms = int(spec["_s_ms"])
        self._e_ms = int(spec["_e_ms"])
        self._l2_db = str(spec["_l2_db"])
        self._liq_db = str(spec["_liq_db"])
        self._l2: Dict[str, Tuple[List[int], List[Any]]] = {}
        self._liq: Dict[str, List[Tuple[int, float, str]]] = {}

    def update(self, event: Any) -> None:  # stateless per-bar; DBs hold the data
        return

    def _l2_for(self, sym: str) -> Tuple[List[int], List[Any]]:
        if sym not in self._l2:
            db = sqlite3.connect(f"file:{self._l2_db}?mode=ro", uri=True)
            try:
                rows = db.execute(
                    "SELECT timestamp_ms, oir FROM l2_snapshots "
                    "WHERE symbol=? AND timestamp_ms BETWEEN ? AND ? "
                    "ORDER BY timestamp_ms",
                    (sym, self._s_ms - self._MAX_OIR_AGE_MS, self._e_ms),
                ).fetchall()
            finally:
                db.close()
            self._l2[sym] = ([int(r[0]) for r in rows], [r[1] for r in rows])
        return self._l2[sym]

    def _liq_for(self, sym: str) -> List[Tuple[int, float, str]]:
        if sym not in self._liq:
            db = sqlite3.connect(f"file:{self._liq_db}?mode=ro", uri=True)
            try:
                rows = db.execute(
                    "SELECT timestamp_ms, notional_usd, side FROM liquidation_events "
                    "WHERE symbol=? AND timestamp_ms BETWEEN ? AND ? "
                    "ORDER BY timestamp_ms",
                    (sym, self._s_ms - 3_600_000, self._e_ms),
                ).fetchall()
            finally:
                db.close()
            self._liq[sym] = [
                (int(r[0]), float(r[1] or 0.0), str(r[2])) for r in rows
            ]
        return self._liq[sym]

    def _oir_at(self, sym: str, ts: int) -> Optional[float]:
        ts_l, oir_l = self._l2_for(sym)
        i = bisect.bisect_right(ts_l, ts) - 1
        if i < 0 or ts - ts_l[i] > self._MAX_OIR_AGE_MS:
            return None
        v = oir_l[i]
        return float(v) if v is not None else None

    def _aligned_liq_usd(self, sym: str, ts: int, fade_side: str) -> float:
        # Short fade -> the deviation is UP -> liquidated SHORTS are the fuel.
        want = "short" if fade_side == "short" else "long"
        lo = ts - self._liq_min * 60_000
        return sum(
            n for t, n, s in self._liq_for(sym)
            if lo < t <= ts and s == want
        )

    def allow(self, event: Any, sig: Any) -> bool:
        ts = int(event.timestamp_ms)
        if self._mode:
            oir = self._oir_at(event.symbol, ts)
            if oir is None:
                return False
            thr = self._thr
            if sig.side == "short":
                ok = oir >= thr if self._mode == "move" else oir <= -thr
            else:
                ok = oir <= -thr if self._mode == "move" else oir >= thr
            if not ok:
                return False
        if self._liq_veto is not None:
            if self._aligned_liq_usd(event.symbol, ts, sig.side) > float(self._liq_veto):
                return False
        return True


def _vwap_cfg() -> Tuple[Dict[str, Any], Dict[str, Any], str, float, float, float]:
    """Shared config plumbing for the VWAP families (live bot.db only —
    the same source Night 2 used; no per-window seams)."""
    from src.utils.config import load_config  # noqa: E402
    cfg = load_config(str(ROOT / "config" / "settings.yaml"))
    fade_section = dict(cfg.get("strategy.vwap_deviation", {}) or {})
    live_path = str(cfg.get("database.path", "data/live/bot.db"))
    initial_capital = float(
        cfg.get("backtest.initial_capital", cfg.get("risk.initial_capital", 10_000.0)))
    commission_pct = float(cfg.get("backtest.commission_pct", 0.04))
    slippage_bps = float(cfg.get("backtest.slippage_bps", 2.0))
    return cfg, fade_section, live_path, initial_capital, commission_pct, slippage_bps


def _window_ms(start: str, end: str) -> Tuple[int, int]:
    s_ms = int(datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
    e_ms = int(datetime.strptime(end, "%Y-%m-%d").replace(
        hour=23, minute=59, second=59, microsecond=999000,
        tzinfo=timezone.utc).timestamp() * 1000)
    return s_ms, e_ms


# ---------------------------------------------------------------------------
# Family: vwap_exit_econ — Q7 exit-economics sweep (added 2026-09-10).
#
# QUEUE.md preregistration: the 4-window baseline bleeds net -151.09 / PF 0.9
# / n=251 (Night 2 artifact). Entry-side sweeps already failed — the open
# question is whether the loss is exit-side give-back. Fixed 5-cell grid:
# exits only, entry params frozen at production values.
# ---------------------------------------------------------------------------

VWAP_EXIT_ECON_GRID: Tuple[Dict[str, Any], ...] = (
    {},                                   # baseline: production exits
    {"exit_z_threshold": 0.5},            # exit earlier on partial reversion
    {"exit_z_threshold": 0.15},           # let winners run closer to VWAP
    {"take_profit_r_multiple": 1.5},      # tighter TP (1.5R vs 2.0R)
    {"max_hold_hours": 2},                # tighter time stop (2h vs 4h)
)


def vwap_exit_econ_family() -> Tuple[List[str], Callable[..., Dict[str, Any]], Callable[..., Any]]:
    """Wire the Q7 exit-economics family (config-dict overrides only)."""
    cfg, fade_section, live_path, initial_capital, commission_pct, slippage_bps = _vwap_cfg()

    def tag_for(ov: Dict[str, Any]) -> str:
        if not ov:
            return "baseline (prod exits)"
        return ",".join(f"{k}={v}" for k, v in sorted(ov.items()))

    def run_one(start: str, end: str, symbols: List[str],
                overrides: Dict[str, Any]) -> Dict[str, Any]:
        s_ms, e_ms = _window_ms(start, end)
        return _vwap_fade_run_one(
            fade_section, live_path, symbols, s_ms, e_ms,
            initial_capital, commission_pct, slippage_bps, overrides)

    return [tag_for(ov) for ov in VWAP_EXIT_ECON_GRID], run_one, cfg


# ---------------------------------------------------------------------------
# Family: vwap_exhaustion — Q4 volume-exhaustion inversion (§1.2).
#
# QUEUE.md preregistration: reversion wants seller/buyer volume DYING, not
# the production 1.5x surge confirmation. buy_volume/sell_volume are
# persisted on candle rows and now passed through db_candle_to_ind; the gate
# vetoes entries where the aggressor side is still accelerating.
# ---------------------------------------------------------------------------

VWAP_EXHAUSTION_GRID: Tuple[Dict[str, Any], ...] = (
    {"overrides": {}, "gate": None},                                  # baseline
    {"overrides": {"volume_surge": 0.0}, "gate": None},               # ablation: no filter
    {"overrides": {"volume_surge": 0.0}, "gate": "decay"},            # aggressor decaying
    {"overrides": {"volume_surge": 0.0}, "gate": "below_mean"},       # aggressor below own mean
)


def vwap_exhaustion_family() -> Tuple[List[str], Callable[..., Dict[str, Any]], Callable[..., Any]]:
    """Wire the Q4 volume-exhaustion family (config-dict + harness gate)."""
    cfg, fade_section, live_path, initial_capital, commission_pct, slippage_bps = _vwap_cfg()

    def tag_for(cell: Dict[str, Any]) -> str:
        ov, gate = cell.get("overrides") or {}, cell.get("gate")
        if not ov and not gate:
            return "baseline (prod surge=1.5)"
        if not gate:
            return "no_vol_filter"
        return f"exhaust_{gate}"

    def run_one(start: str, end: str, symbols: List[str],
                cell: Dict[str, Any]) -> Dict[str, Any]:
        s_ms, e_ms = _window_ms(start, end)
        return _vwap_fade_run_one(
            fade_section, live_path, symbols, s_ms, e_ms,
            initial_capital, commission_pct, slippage_bps,
            dict(cell.get("overrides") or {}), gate_kind=cell.get("gate"))

    return [tag_for(c) for c in VWAP_EXHAUSTION_GRID], run_one, cfg


# ---------------------------------------------------------------------------
# Family: vwap_deceleration — Q5 deceleration confirmation (§1.1).
#
# QUEUE.md preregistration: don't enter on the threshold cross; wait for the
# z-score to stop making new extremes. The gate recomputes the same z-score
# series from the 1h deque and tracks the running excursion extreme.
# ---------------------------------------------------------------------------

VWAP_DECELERATION_GRID: Tuple[Dict[str, Any], ...] = (
    {"overrides": {}, "gate": None},                        # baseline
    {"overrides": {}, "gate": "retrace_0.15"},              # |z| <= extreme - 0.15
    {"overrides": {}, "gate": "retrace_0.30"},              # |z| <= extreme - 0.30
    {"overrides": {}, "gate": "counter_close"},             # bar closes against move
)


def vwap_deceleration_family() -> Tuple[List[str], Callable[..., Dict[str, Any]], Callable[..., Any]]:
    """Wire the Q5 deceleration family (config-dict + harness gate)."""
    cfg, fade_section, live_path, initial_capital, commission_pct, slippage_bps = _vwap_cfg()
    base_z = float(fade_section.get("z_threshold", 2.5))

    def tag_for(cell: Dict[str, Any]) -> str:
        gate = cell.get("gate")
        return "baseline" if not gate else f"decel_{gate}"

    def run_one(start: str, end: str, symbols: List[str],
                cell: Dict[str, Any]) -> Dict[str, Any]:
        s_ms, e_ms = _window_ms(start, end)
        # _DecelGate needs the excursion threshold — thread it as a
        # harness-only override key (popped inside make(), never reaches
        # the strategy's params).
        overrides = dict(cell.get("overrides") or {})
        overrides["_decel_thr"] = base_z
        return _vwap_fade_run_one(
            fade_section, live_path, symbols, s_ms, e_ms,
            initial_capital, commission_pct, slippage_bps,
            overrides, gate_kind=cell.get("gate"))

    return [tag_for(c) for c in VWAP_DECELERATION_GRID], run_one, cfg


# ---------------------------------------------------------------------------
# Family: vwap_fade_oir_liq — Q14 order-flow gates on VWAP fades.
#
# QUEUE.md preregistration (2026-09-17): the live-paper autopsy of
# VWAPDeviation showed the reversion mechanic itself is profitable
# (14 vwap_reverted exits: +451 USD) and the damage is concentrated in 6
# stop-outs (-458) plus max-hold bleed (-138) — the classic mean-reversion
# tail. Live entry_OIR records hint the stop-outs entered with the book
# pushing the deviation (reverted avg raw OIR +0.28 vs stopped -0.30),
# and the biggest loss (HYPE -204) sat in an ask-heavy book during what
# looks like an active cascade. The 40-cell refinement program never
# tested order-flow gates because light replay has no OIR feed — this
# family closes that hole by having the gate read l2_snapshots /
# liquidation_events directly (harness-local gate, never shipped to src/).
#
# Grid (5 cells = 20 runs at K=4, exactly the session cap):
#   0 baseline            — no gate (production fade as-is)
#   1 oir_move_0.4        — production confirm semantics, finally exercised
#                           with real L2 data (short needs oir>=+0.4)
#   2 oir_fade_0.2        — literature: enter only when the book stopped
#                           pushing the deviation (short needs oir<=-0.2)
#   3 liq_50k_15m         — veto fades into an active aligned cascade
#   4 oir_fade_0.2+liq    — combined
# ---------------------------------------------------------------------------

VWAP_OIR_LIQ_GRID: Tuple[Dict[str, Any], ...] = (
    {"gate": None},
    {"gate": {"kind": "oir_liq", "oir_mode": "move", "oir_thr": 0.4}},
    {"gate": {"kind": "oir_liq", "oir_mode": "fade", "oir_thr": 0.2}},
    {"gate": {"kind": "oir_liq", "liq_veto_usd": 50_000.0, "liq_lookback_min": 15}},
    {"gate": {"kind": "oir_liq", "oir_mode": "fade", "oir_thr": 0.2,
              "liq_veto_usd": 50_000.0, "liq_lookback_min": 15}},
)


def vwap_fade_oir_liq_family() -> Tuple[List[str], Callable[..., Dict[str, Any]], Callable[..., Any]]:
    """Wire the Q14 order-flow gate family to the shared VWAP-fade harness."""
    cfg, fade_section, live_path, initial_capital, commission_pct, slippage_bps = _vwap_cfg()
    research_path = str(cfg.get("research.database.path", ""))
    if not research_path:
        raise ValueError("vwap_fade_oir_liq requires research.database.path "
                         "(l2_snapshots live there)")

    def tag_for(cell: Dict[str, Any]) -> str:
        g = cell.get("gate")
        if not g:
            return "baseline"
        parts: List[str] = []
        if g.get("oir_mode"):
            parts.append(f"oir_{g['oir_mode']}_{g.get('oir_thr')}")
        if g.get("liq_veto_usd") is not None:
            parts.append(f"liq<{int(g['liq_veto_usd'] / 1000)}k_{g.get('liq_lookback_min', 15)}m")
        return "+".join(parts)

    def run_one(start: str, end: str, symbols: List[str],
                cell: Dict[str, Any]) -> Dict[str, Any]:
        s_ms, e_ms = _window_ms(start, end)
        gate = cell.get("gate")
        if isinstance(gate, dict):
            gate = dict(gate)
            gate["_s_ms"], gate["_e_ms"] = s_ms, e_ms
            gate["_l2_db"], gate["_liq_db"] = research_path, live_path
        return _vwap_fade_run_one(
            fade_section, live_path, symbols, s_ms, e_ms,
            initial_capital, commission_pct, slippage_bps,
            dict(cell.get("overrides") or {}), gate_kind=gate)

    return [tag_for(c) for c in VWAP_OIR_LIQ_GRID], run_one, cfg


# ---------------------------------------------------------------------------
# Family: iv_thresholds — high/low-IV cut sweep (Night 3).
#
# QUEUE.md preregistration: the IV gate variant "both strategies only in
# high_iv" showed +42.99 USD (n=13) on the single 05-18..08-07 window and
# was never confirmed robustly on independent windows. This family sweeps
# the high_iv cut itself — the canonical cut lives in
# src/data/dvol_feed.py (IV_HIGH_PCT = 66.7): baseline = NO IV gate (raw
# strategies) vs high_iv-only at 63.3 (lower tercile) / 66.7 (canonical) /
# 70 (strict). The gate is applied POST-HOC per trade — a filter on the
# SAME raw trade set the production shadow decision (iv_gate_shadow)
# classifies — so no strategy code, settings.yaml, or frozen-window value
# moves (allowed surface).
#
# DVOL loads from the persisted research DB (dvol_daily, written by the
# production DvolFeed) — NO network fetch: an overnight run must not
# depend on Deribit being reachable. Missing coverage is a hard error (a
# silent empty classification would fabricate evidence).
#
# Statistical reality (QUEUE.md, data facts 2026-09-09): DVOL starts
# 2026-06-14, so the historical span clamps to 06-14..09-08 → K=3 windows.
# At K=3 the exact sign-flip noise gate cannot pass (all-positive floors
# at p=2^-3 = 12.5% > alpha=0.10) — this session is the pre-declared
# ACCUMULATOR: INCONCLUSIVE/DISCARD are the only possible verdicts; the
# run grows the artifact sample and exercises the harness end-to-end.
# ---------------------------------------------------------------------------

IV_THRESHOLDS_GRID: Tuple[Optional[float], ...] = (
    None,   # baseline: no IV gate — the raw strategies as production runs them
    63.3,   # high_iv-only, lower tercile cut
    66.7,   # high_iv-only, canonical cut (matches the +42.99 evidence)
    70.0,   # high_iv-only, strict cut
)

IV_THRESHOLDS_SPAN = ("2026-06-14", "2026-09-08")  # DVOL-bounded; see block docstring

# Raw-trade cache: the engine pass per (window, symbols) is IDENTICAL for
# every cut (the gate only filters), so a 4-cell sweep pays one engine run
# per window per strategy, not one per cell.
_IV_RAW_CACHE: Dict[Tuple[str, str, Tuple[str, ...]], List[Dict[str, Any]]] = {}


def apply_iv_gate(
    raw: List[Dict[str, Any]], cut: Optional[float]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split raw trades into (kept, blocked) at the cut — pure, no DB.

    A trade is kept iff its trailing-30d IV percentile (last completed DVOL
    day, no lookahead) is strictly above the cut. Trades with no percentile
    (``_iv_pct`` None — before DVOL coverage) are ALWAYS blocked: an
    unclassifiable trade must never silently survive an IV gate.
    """
    if cut is None:
        return list(raw), []
    kept: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    for t in raw:
        pct = t.get("_iv_pct")
        if pct is not None and float(pct) > float(cut):
            kept.append(t)
        else:
            blocked.append(t)
    return kept, blocked


def iv_cell_from_raw(
    raw: List[Dict[str, Any]], kept: List[Dict[str, Any]],
    blocked: List[Dict[str, Any]], cut: Optional[float],
    spec_names: Sequence[str],
) -> Dict[str, Any]:
    """Build the runner's per-window cell dict from a raw/kept split."""
    pnls = [float(t.get("pnl_usd", 0.0) or 0.0) for t in kept]
    return {
        "iv_cut": cut,
        "n_trades": len(pnls),
        "total_pnl_usd": round(sum(pnls), 2),
        "gross_win_usd": round(sum(p for p in pnls if p > 0), 2),
        "gross_loss_usd": round(abs(sum(p for p in pnls if p < 0)), 2),
        "trade_pnls": [round(p, 2) for p in pnls],
        "trade_symbols": [str(t.get("symbol") or "") for t in kept],
        "trades": kept,
        "n_raw": len(raw),
        "n_no_iv": sum(1 for t in raw if t.get("_iv_pct") is None),
        "n_blocked": len(blocked),
        "blocked_pnl_usd": round(
            sum(float(t.get("pnl_usd", 0.0) or 0.0) for t in blocked), 2
        ),
        "n_by_strategy": {
            name: sum(1 for t in kept if t.get("_strategy") == name)
            for name in spec_names
        },
    }


def _load_dvol_series(
    symbols: List[str], start_ms: int, end_ms: int
) -> Tuple[Dict[str, List[Tuple[int, Optional[float]]]], List[Tuple[int, Optional[float]]]]:
    """Per-symbol daily IV-percentile series from the persisted ``dvol_daily``.

    Same shape the A/B harness builds from ``fetch_dvol`` — without touching
    the network. Both currencies are loaded (SOL/HYPE inherit the BTC index
    via ``dvol_series_for``). Raises if a currency has no closes: an
    overnight run must fail loud rather than classify everything low_iv.
    """
    from src.data.dvol_feed import (  # noqa: E402
        DVOL_WINDOW_DAYS,
        build_iv_percentile,
        dvol_series_for,
    )
    from src.data.research_database import ResearchDatabase  # noqa: E402

    rdb = ResearchDatabase.open()
    try:
        raw: Dict[str, List[Tuple[int, float]]] = {}
        for ccy in ("BTC", "ETH"):
            # +60d lookback so the first labels have a full trailing window
            rows = rdb.load_dvol_daily(ccy, start_ms - 60 * 86_400_000, end_ms)
            if not rows:
                raise RuntimeError(
                    f"dvol_daily has no {ccy} closes — run the bot's DVOL "
                    f"feed first; refusing to fabricate IV classifications"
                )
            raw[ccy] = rows
    finally:
        rdb.close()
    btc_iv = build_iv_percentile(raw["BTC"], DVOL_WINDOW_DAYS)
    eth_iv = build_iv_percentile(raw["ETH"], DVOL_WINDOW_DAYS)
    return {s: dvol_series_for(s, btc_iv, eth_iv) for s in symbols}, btc_iv


# The K=4 window floor the noise gate needs (same constant the nightly
# wrapper enforces at runtime — a coverage-gated session can never KEEP at
# K=3: the sign-flip null floors at 2^-3 = 12.5% > alpha=0.10).
IV_COVERAGE_MIN_WINDOWS = 4
# The preregistered gate is ~115d of DVOL coverage (QUEUE.md Night 3).
# Counting windows alone admits a 2-day remainder stub as "window 4" —
# observed 2026-09-12/13: the nightly ran the sweep hourly at 91d coverage.
IV_COVERAGE_MIN_DAYS = 115


def dvol_gate_blocked_reason(
    start: str, end: str, split_days: int = 30
) -> Optional[str]:
    """None when DVOL coverage supports the reopen, else the BLOCKED reason.

    Requires BOTH >= IV_COVERAGE_MIN_DAYS of coverage AND K=4 windows —
    window-count alone treats a stub remainder as a full window.
    """
    span_days = (
        datetime.strptime(end, "%Y-%m-%d")
        - datetime.strptime(start, "%Y-%m-%d")
    ).days
    k = coverage_window_count(start, end, split_days)
    if span_days < IV_COVERAGE_MIN_DAYS or k < IV_COVERAGE_MIN_WINDOWS:
        return (
            f"coverage: DVOL {start}..{end} -> {span_days}d, K={k} "
            f"< {IV_COVERAGE_MIN_WINDOWS} - need >= {IV_COVERAGE_MIN_DAYS}d "
            f"for the K=4 noise-gate floor; not running"
        )
    return None


def dvol_span_from_rows(
    rows: List[Tuple[int, float]],
) -> Tuple[str, str]:
    """ISO (start, end) days spanned by a ``dvol_daily`` coverage series.

    Pure: takes the rows the research DB would return, so the span logic is
    unit-testable without a DB. Raises on empty coverage — an overnight run
    must fail loud rather than fabricate a span.
    """
    if not rows:
        raise RuntimeError(
            "dvol_daily has no closes — run the bot's DVOL feed first; "
            "refusing to invent a span"
        )
    start_ms, end_ms = rows[0][0], rows[-1][0]
    fmt = lambda ms: datetime.fromtimestamp(  # noqa: E731
        ms / 1000.0, tz=timezone.utc
    ).strftime("%Y-%m-%d")
    return fmt(start_ms), fmt(end_ms)


def dvol_coverage_span() -> Tuple[str, str]:
    """Coverage bounds of the persisted ``dvol_daily`` (BTC currency) — the
    same persisted table the family classifies from, never the network.
    ``--end dvol`` on the CLI resolves the sweep span from this, so the
    Night 3 reopen needs no manual date arithmetic: when the coverage
    reaches ~115d the span yields K=4 and the run proceeds.
    """
    from src.data.research_database import ResearchDatabase  # noqa: E402

    rdb = ResearchDatabase.open()
    try:
        rows = rdb.load_dvol_daily(
            "BTC", 0, int(time.time() * 1000) + 86_400_000
        )
    finally:
        rdb.close()
    return dvol_span_from_rows(rows)


def coverage_window_count(start: str, end: str, split_days: int = 30) -> int:
    """Non-overlapping windows the resolved span produces — the K the
    noise gate would run at. Same splitter the sweep uses."""
    from scripts.research.regime_router_a_b_test import split_windows  # noqa: E402

    return len(split_windows(start, end, split_days))


def iv_thresholds_family() -> Tuple[List[str], Callable[..., Dict[str, Any]], Callable[..., Any]]:
    """Wire the iv_thresholds family — post-hoc IV-gate cut sweep.

    Raw trades come from the regime-router harness (``run_strategy``: full
    production gate chain, router OFF — the same raw-trade convention as the
    regime-router and iv_high_only A/Bs). The gate itself is applied post-hoc
    per trade exactly like ``iv_high_only_ab_split`` and the production shadow
    decision: keep iff trailing-30d DVOL percentile > cut. SOL/HYPE inherit
    the BTC index (global proxy rule).

    Imports inside this function so ``--selftest`` never pulls the strategies.
    """
    from scripts.research.iv_high_only_ab_split import SPECS  # noqa: E402
    from scripts.research.regime_router_a_b_test import ms, run_strategy  # noqa: E402
    from src.data.database import Database  # noqa: E402
    from src.data.dvol_feed import iv_pct_at  # noqa: E402
    from src.utils.config import load_config  # noqa: E402

    cfg = load_config(str(ROOT / "config" / "settings.yaml"))
    db = Database(str(cfg.get("database.path", "data/live/bot.db")), read_only=True)
    spec_names = [name for name, _cls, _path in SPECS]

    def tag_for(cut: Optional[float]) -> str:
        return "no gate (baseline)" if cut is None else f"high_iv>{cut}"

    def run_one(start: str, end: str, symbols: List[str],
                cut: Optional[float]) -> Dict[str, Any]:
        try:
            s_ms, e_ms = ms(start), ms(end, True)
            key = (start, end, tuple(symbols))
            raw = _IV_RAW_CACHE.get(key)
            if raw is None:
                trades: List[Dict[str, Any]] = []
                for name, cls, path in SPECS:
                    for t in run_strategy(cfg, db, cls, path, s_ms, e_ms, symbols):
                        t["_strategy"] = name
                        trades.append(t)
                iv_by_sym, btc_iv = _load_dvol_series(symbols, s_ms, e_ms)
                for t in trades:
                    series = iv_by_sym.get(str(t.get("symbol")), btc_iv)
                    t["_iv_pct"] = iv_pct_at(series, int(t.get("entry_time") or 0))
                _IV_RAW_CACHE[key] = trades
                raw = trades
            kept, blocked = apply_iv_gate(raw, cut)
            return iv_cell_from_raw(raw, kept, blocked, cut, spec_names)
        except Exception as exc:  # noqa: BLE001 — a failed cell must not kill the sweep
            return {"error": f"{type(exc).__name__}: {exc}", "iv_cut": cut}

    tags = [tag_for(c) for c in IV_THRESHOLDS_GRID]
    return tags, run_one, cfg


# ---------------------------------------------------------------------------
# sma_rebalance — research port of "Trend Rebalance Map [Herman]" (Pine v6,
# github.com/HermanTrading). Candle-only: no microstructure needed.
#
# Faithful mapping of the Pine semantics onto light_replay:
#   * entry  = close of the confirm bar (process_orders_on_close = true)
#   * long   = close crosses ABOVE sma50 while sma50 < sma200 (the author's
#     direction — a "rebalance" toward the slow average, NOT trend-follow)
#   * short  = close crosses below sma50 while sma50 > sma200
#   * gate   = |sma50 - sma200| / close >= sep_pct (points -> % of price)
#   * TP     = current sma200 ("dynamic" follows it, "locked" freezes at
#     entry) or a fixed % — checked on the bar's own high/low
#   * SL     = 1R-to-TP (mirror of entry->initial-TP distance) or fixed % —
#     hard stop checked on bar extremes by the replay itself
#   * 1 position per symbol; the bar that closed a trade cannot re-enter
#     (light_replay `continue`s after settle, same as Pine's lastExitBar)
# Fidelity note: TP exits settle at bar CLOSE (not the level) — slightly
# conservative for "sma200" targets since price typically trades past the
# level before closing. SL exits fill at the stop level via light_replay,
# now confirmed at intrabar_tf granularity.
# ---------------------------------------------------------------------------


class _SMARebalanceStrategy:
    """light_replay protocol port of the Pine v6 engine (one per symbol)."""

    def __init__(self, symbol: str, params: Dict[str, Any]):
        self.symbol = symbol
        p = params
        self.fast = int(p.get("sma_fast", 50))
        self.slow = int(p.get("sma_slow", 200))
        self.sep_pct = float(p.get("sep_pct", 0.0015))
        self.tp_mode = str(p.get("tp_mode", "sma200"))      # sma200|fixed
        self.tp_dynamic = bool(p.get("tp_dynamic", True))   # sma200 only
        self.tp_fixed_pct = float(p.get("tp_fixed_pct", 0.015))
        self.sl_mode = str(p.get("sl_mode", "r1"))          # r1|fixed
        self.sl_fixed_pct = float(p.get("sl_fixed_pct", 0.0075))
        self.size_pct = float(p.get("size_pct", 0.01))

        self._closes: "collections.deque" = collections.deque(maxlen=self.slow)
        self._prev_close: Optional[float] = None
        self._prev_sma_fast: Optional[float] = None
        # entry context stashed when a signal fires; adopted by on_position
        self._sig_ctx: Optional[Dict[str, Any]] = None
        self._pos_key: Optional[int] = None
        self._tp_price: Optional[float] = None
        self._tp_dyn: bool = True

    def _smas(self) -> Tuple[Optional[float], Optional[float]]:
        n = len(self._closes)
        if n < self.slow:
            return None, None
        cl = list(self._closes)
        return (sum(cl[-self.fast:]) / self.fast,
                sum(cl) / self.slow)

    def on_data(self, event: Any) -> Any:
        bar = event.candle_15m
        close = float(bar.close)
        self._closes.append(close)
        sma_f, sma_s = self._smas()
        sig = None
        if sma_f is not None and self._prev_sma_fast is not None:
            sep_ok = abs(sma_f - sma_s) / close >= self.sep_pct
            crossed_up = self._prev_close <= self._prev_sma_fast and close > sma_f
            crossed_dn = self._prev_close >= self._prev_sma_fast and close < sma_f
            side = None
            if crossed_up and sma_f < sma_s and sep_ok:
                side = "long"
            elif crossed_dn and sma_f > sma_s and sep_ok:
                side = "short"
            if side is not None:
                if self.tp_mode == "sma200":
                    tp = sma_s
                else:
                    tp = (close * (1 + self.tp_fixed_pct) if side == "long"
                          else close * (1 - self.tp_fixed_pct))
                if self.sl_mode == "r1":
                    sl_pct = abs(tp - close) / close
                else:
                    sl_pct = self.sl_fixed_pct
                self._sig_ctx = {"tp": tp, "tp_dynamic": self.tp_dynamic}
                sig = types.SimpleNamespace(
                    symbol=self.symbol, side=side, strategy="sma_rebalance",
                    size_pct=self.size_pct, stop_loss_pct=sl_pct)
        self._prev_close = close
        self._prev_sma_fast = sma_f
        return sig

    def on_position(self, pos: Any, event: Any) -> Any:
        if self._pos_key != pos.entry_time_ms:
            # adopt the context stashed when this position's signal fired
            self._pos_key = pos.entry_time_ms
            ctx = self._sig_ctx or {}
            self._tp_price = ctx.get("tp")
            self._tp_dyn = ctx.get("tp_dynamic", True)
        if self._tp_price is None:
            return None
        bar = event.candle_15m
        tp = self._tp_price
        if self.tp_mode == "sma200" and self._tp_dyn:
            _, sma_s = self._smas()
            if sma_s is not None:
                tp = sma_s
        hit = ((pos.side == "long" and float(bar.high) >= tp) or
               (pos.side == "short" and float(bar.low) <= tp))
        if not hit:
            return None
        reason = "tp_sma200" if self.tp_mode == "sma200" else "tp_fixed"
        return types.SimpleNamespace(reason=reason)


SMA_REBALANCE_GRID: List[Dict[str, Any]] = [
    # baseline — author's defaults adapted to crypto % (30pts on NQ~23k ≈
    # 0.13%; TP at the slow SMA, dynamic; SL = 1R to the entry TP)
    {"sep_pct": 0.0015, "tp_mode": "sma200", "tp_dynamic": True,
     "sl_mode": "r1"},
    # stricter trend-separation filter
    {"sep_pct": 0.0030, "tp_mode": "sma200", "tp_dynamic": True,
     "sl_mode": "r1"},
    # looser filter — does the gate add or remove trades?
    {"sep_pct": 0.0005, "tp_mode": "sma200", "tp_dynamic": True,
     "sl_mode": "r1"},
    # locked-at-entry target (no dynamic drift while open)
    {"sep_pct": 0.0015, "tp_mode": "sma200", "tp_dynamic": False,
     "sl_mode": "r1"},
    # fixed asymmetric bracket (TP 1.5% / SL 0.75%)
    {"sep_pct": 0.0015, "tp_mode": "fixed", "tp_fixed_pct": 0.015,
     "sl_mode": "fixed", "sl_fixed_pct": 0.0075},
]


def sma_rebalance_family() -> Tuple[List[str], Callable, Dict[str, Any]]:
    """Trend Rebalance Map [Herman] port — candle-only, 15m confirm bars.

    Returns (tags, run_one, cfg). No db_specs — live bot.db covers the
    whole span (SMA200 warmup eats ~2d per window; documented cost).
    """
    from scripts.research.backtest_vwap_trend_vs_fade import light_replay  # noqa: E402
    cfg, _fade, live_path, initial_capital, commission_pct, slippage_bps = _vwap_cfg()

    def tag_for(p: Dict[str, Any]) -> str:
        tp = ("sma200-" + ("dyn" if p.get("tp_dynamic", True) else "lock")
              if p.get("tp_mode") == "sma200" else f"fixed{p['tp_fixed_pct']*100:.1f}%")
        sl = ("1R" if p.get("sl_mode") == "r1"
              else f"fixed{p['sl_fixed_pct']*100:.2f}%")
        return f"sep{p['sep_pct']*100:.2f}% tp={tp} sl={sl}"

    def run_one(start: str, end: str, symbols: List[str],
                params: Dict[str, Any]) -> Dict[str, Any]:
        s_ms, e_ms = _window_ms(start, end)
        try:
            from src.data.database import Database
            db = Database(Path(live_path), read_only=True)
            trades_all: List[Dict[str, Any]] = []
            per_symbol: Dict[str, Dict[str, Any]] = {}
            for sym in symbols:
                strategy = _SMARebalanceStrategy(sym, params)
                res = light_replay(
                    db, strategy, [sym], s_ms, e_ms,
                    bar_tf="15m",
                    initial_capital=initial_capital,
                    commission_pct=commission_pct,
                    slippage_bps=slippage_bps,
                    intrabar_tf="1m",
                )
                trs = list(res.get("trades", []) or [])
                for t in trs:
                    t["trade_symbol"] = sym
                trades_all.extend(trs)
                per_symbol[sym] = {
                    "n_trades": len(trs),
                    "total_pnl_usd": round(
                        sum(float(t.get("pnl_usd", 0.0)) for t in trs), 2),
                }
        except Exception as exc:  # noqa: BLE001 — a failed cell must not kill the sweep
            return {"error": f"{type(exc).__name__}: {exc}",
                    "params": dict(params)}

        pnls = [float(t.get("pnl_usd", 0.0)) for t in trades_all]
        exits: Dict[str, Dict[str, float]] = {}
        for t in trades_all:
            r = str(t.get("exit_reason") or "unknown")
            exits.setdefault(r, {"n": 0, "pnl_usd": 0.0})
            exits[r]["n"] += 1
            exits[r]["pnl_usd"] += float(t.get("pnl_usd", 0.0))
        return {
            "params": dict(params),
            "n_trades": len(pnls),
            "total_pnl_usd": round(sum(pnls), 2),
            "gross_win_usd": round(sum(p for p in pnls if p > 0), 2),
            "gross_loss_usd": round(abs(sum(p for p in pnls if p < 0)), 2),
            "trade_pnls": [round(p, 2) for p in pnls],
            "trade_symbols": [str(t.get("trade_symbol") or t.get("symbol") or "")
                              for t in trades_all],
            "trades_summary": {
                k: {"n": int(v["n"]), "pnl_usd": round(v["pnl_usd"], 2)}
                for k, v in sorted(exits.items())
            },
            "trades": trades_all,
            "per_symbol": per_symbol,
            "cost_model": {"commission_pct": commission_pct,
                           "slippage_bps": slippage_bps},
            "sizing_convention": "per-symbol isolated capital (same for baseline and variants)",
        }

    tags = [tag_for(p) for p in SMA_REBALANCE_GRID]
    return tags, run_one, cfg


# ---------------------------------------------------------------------------
# toptrader_fade — contrarian port of TopTraderFlow (backlog §inversion).
# Fades extreme top-wallet net_bias. Replay: scripts/research/
# toptrader_fade_replay.py — entry at first 1m open after the sample,
# intrabar SL-before-TP, hourly funding charged from live bot.db, tier-0
# taker fees both sides. Data: research DB bias samples + candles_1m
# (2026-08-11→), funding live bot.db.
# ---------------------------------------------------------------------------

TOPTRADER_FADE_GRID: List[Dict[str, Any]] = [
    # baseline — production bias_threshold mirrored to the fade side
    {"bias_threshold": 0.55},
    # stronger consensus only
    {"bias_threshold": 0.70},
    # extreme consensus only (HYPE avg|bias| ~0.85 makes this thin but real)
    {"bias_threshold": 0.85},
    # thin-wallet filter: require >=3 tracked wallets (backlog caveat)
    {"bias_threshold": 0.55, "min_wallets": 3},
    # asymmetric bracket — reversion catches (wider SL, tighter TP)
    {"bias_threshold": 0.55, "sl_pct": 0.03, "tp_pct": 0.015},
]


def toptrader_fade_family() -> Tuple[List[str], Callable, Dict[str, Any]]:
    """Fade top-trader extreme bias — bespoke replay (not light_replay).

    Returns (tags, run_one, cfg). No db_specs: sources are fixed
    (bias+1m candles from research DB, funding from live bot.db).
    """
    from scripts.research.toptrader_fade_replay import (  # noqa: E402
        LIVE_DB, RESEARCH_DB, load_1m, load_bias, load_funding, replay_fade,
    )
    from src.utils.config import load_config  # noqa: E402
    cfg = load_config(str(ROOT / "config" / "settings.yaml"))

    def tag_for(p: Dict[str, Any]) -> str:
        tag = f"thr={p['bias_threshold']}"
        if p.get("min_wallets"):
            tag += f" minW{p['min_wallets']}"
        if p.get("sl_pct") or p.get("tp_pct"):
            tag += (f" sl{float(p.get('sl_pct', 0.02)) * 100:.1f}%"
                    f"/tp{float(p.get('tp_pct', 0.02)) * 100:.1f}%")
        return tag

    def run_one(start: str, end: str, symbols: List[str],
                params: Dict[str, Any]) -> Dict[str, Any]:
        s_ms, e_ms = _window_ms(start, end)
        try:
            trades_all: List[Dict[str, Any]] = []
            per_symbol: Dict[str, Dict[str, Any]] = {}
            for sym in symbols:
                bias = load_bias(RESEARCH_DB, sym, s_ms, e_ms)
                # extend candle span past the window so late entries settle
                c_ts, c_ohlc = load_1m(
                    RESEARCH_DB, sym, s_ms, e_ms + 48 * 3_600_000)
                funding = load_funding(LIVE_DB, sym)
                trs = replay_fade(bias, c_ts, c_ohlc, funding, sym, params)
                for t in trs:
                    t["trade_symbol"] = sym
                trades_all.extend(trs)
                per_symbol[sym] = {
                    "n_trades": len(trs),
                    "total_pnl_usd": round(
                        sum(float(t["pnl_usd"]) for t in trs), 2),
                    "bias_samples": len(bias),
                }
        except Exception as exc:  # noqa: BLE001 — a failed cell must not kill the sweep
            return {"error": f"{type(exc).__name__}: {exc}",
                    "params": dict(params)}

        pnls = [float(t["pnl_usd"]) for t in trades_all]
        return {
            "params": dict(params),
            "n_trades": len(pnls),
            "total_pnl_usd": round(sum(pnls), 2),
            "gross_win_usd": round(sum(p for p in pnls if p > 0), 2),
            "gross_loss_usd": round(abs(sum(p for p in pnls if p < 0)), 2),
            "trade_pnls": [round(p, 2) for p in pnls],
            "trade_symbols": [str(t.get("trade_symbol") or "")
                              for t in trades_all],
            "trades": trades_all,
            "per_symbol": per_symbol,
            "cost_model": {"taker_fee_pct": 0.00045,
                           "funding": "hourly from live bot.db current",
                           "sizing": "$1000 notional per trade fixed"},
        }

    tags = [tag_for(p) for p in TOPTRADER_FADE_GRID]
    return tags, run_one, cfg


# ---------------------------------------------------------------------------
# cvd_vwap — research port of "Anchored Rolling CVDVWAP Signal" (Pine,
# fmzquant/strategies). Candle+volume only (the author's "CVD" is
# cum(volume - sma(volume)) — a volume-anomaly accumulator, NOT buy/sell
# delta, so no L2/trade-tape data needed).
#
# Faithful mapping of the Pine semantics onto light_replay (15m bars):
#   * anchor  = bar where volume == highest(volume, 20); AVWAP then
#     accumulates (h+l+c)*v / (3v) from that bar onward, and the envelope
#     stddev is the running std of closes SINCE the anchor
#   * dip     = ROC(close, 7) <= -thr AND cvd rising AND close < AVWAP
#     -> SHORT entry (author's semantics: momentum, not a fade)
#   * rip     = ROC >= +thr AND cvd rising AND close > AVWAP -> LONG
#   * entry   = close of the signal bar (Pine default, same as
#     process_orders_on_close)
#   * SL      = highest(high, slPeriods) for shorts / lowest(low) for longs
#   * TP      = entry +/- (entry - SL) * tp_r (author's tpPercent=200 -> 2R)
#   * one position per symbol (light_replay); opposite signals while open
#     are dropped (Pine would reverse — documented difference)
# ---------------------------------------------------------------------------


class _CVDVWAPStrategy:
    """light_replay protocol port of Anchored Rolling CVDVWAP Signal."""

    def __init__(self, symbol: str, params: Dict[str, Any]):
        self.symbol = symbol
        p = params
        self.anchor_n = int(p.get("anchor_n", 20))
        self.roc_n = int(p.get("roc_n", 7))
        self.thr = float(p.get("roc_thr_pct", 8.0))
        self.cvd_len = int(p.get("cvd_len", 20))
        self.use_cvd = bool(p.get("use_cvd", True))
        self.use_avwap = bool(p.get("use_avwap", True))
        self.tp_r = float(p.get("tp_r", 2.0))
        self.sl_n = int(p.get("sl_periods", 200))
        self.size_pct = float(p.get("size_pct", 0.01))
        # Q12: optional trend-regime gate — ADX(14,15m) >= adx_min required
        # at signal time. 0.0 disables (Q11 semantics preserved exactly).
        self.adx_min = float(p.get("adx_min", 0.0))

        n_hist = max(self.sl_n, self.anchor_n, self.cvd_len, self.roc_n + 1) + 2
        if self.adx_min > 0.0:
            n_hist = max(n_hist, 2 * 14 + 2)
        self._bars: "collections.deque" = collections.deque(maxlen=n_hist)
        # anchor state (reset on each new rolling-max-volume bar)
        self._num = 0.0
        self._den = 0.0
        self._sum_c = 0.0
        self._cnt = 0
        self._sum_dev = 0.0
        self._anchored = False
        self._cvd = 0.0
        self._cvd_prev = 0.0
        # entry context for on_position (TP level)
        self._sig_ctx: Optional[Dict[str, Any]] = None
        self._pos_key: Optional[int] = None
        self._tp_price: Optional[float] = None

    def on_data(self, event: Any) -> Any:
        bar = event.candle_15m
        h, l, c, v = (float(bar.high), float(bar.low),
                      float(bar.close), float(bar.volume))
        self._bars.append(bar)

        n = len(self._bars)
        vols = [float(b.volume) for b in self._bars]

        # --- anchor: current volume == rolling max -> re-anchor at this bar
        if n >= 2 and v == max(vols[-self.anchor_n:]):
            self._num = (h + l + c) * v
            self._den = 3.0 * v
            self._sum_c = c
            self._cnt = 1
            self._sum_dev = 0.0
            self._anchored = True
        elif self._anchored:
            self._num += (h + l + c) * v
            self._den += 3.0 * v
            self._sum_c += c
            self._cnt += 1
            mean_c = self._sum_c / self._cnt
            self._sum_dev += (c - mean_c) ** 2

        # --- CVD (author's): cum(volume - sma(volume, cvd_len))
        if n >= self.cvd_len:
            self._cvd_prev = self._cvd
            self._cvd += v - sum(vols[-self.cvd_len:]) / self.cvd_len
        cvd_rising = self._cvd > self._cvd_prev

        # --- ROC on closes
        closes = [float(b.close) for b in self._bars]
        if n < self.roc_n + 1 or not self._anchored or self._den == 0:
            return None
        roc = (c / closes[-(self.roc_n + 1)] - 1.0) * 100.0

        avwap = self._num / self._den
        ok_cvd = (not self.use_cvd) or cvd_rising

        # Q12 regime gate: ADX(14) on the same 15m bars
        if self.adx_min > 0.0:
            from src.strategies.indicators import calculate_adx  # noqa: E402
            adx = calculate_adx(list(self._bars), 14)
            if adx is None or adx < self.adx_min:
                return None

        side = None
        if roc <= -self.thr and ok_cvd and (not self.use_avwap or c < avwap):
            side = "short"
        elif roc >= self.thr and ok_cvd and (not self.use_avwap or c > avwap):
            side = "long"
        if side is None:
            return None

        # SL at the sl_n-bar extreme in the adverse direction
        recent = list(self._bars)[-self.sl_n:]
        sl_px = (min(float(b.low) for b in recent) if side == "long"
                 else max(float(b.high) for b in recent))
        sl_pct = abs(c - sl_px) / c
        if sl_pct <= 0 or sl_pct > 0.20:  # degenerate / >20% stop = skip
            return None
        self._sig_ctx = {
            "tp": (c + (c - sl_px) * self.tp_r if side == "long"
                   else c - (sl_px - c) * self.tp_r)
        }
        return types.SimpleNamespace(
            symbol=self.symbol, side=side, strategy="cvd_vwap",
            size_pct=self.size_pct, stop_loss_pct=sl_pct)

    def on_position(self, pos: Any, event: Any) -> Any:
        if self._pos_key != pos.entry_time_ms:
            self._pos_key = pos.entry_time_ms
            self._tp_price = (self._sig_ctx or {}).get("tp")
        if self._tp_price is None:
            return None
        bar = event.candle_15m
        tp = self._tp_price
        hit = ((pos.side == "long" and float(bar.high) >= tp) or
               (pos.side == "short" and float(bar.low) <= tp))
        return types.SimpleNamespace(reason="tp_2r") if hit else None


CVD_VWAP_ADX_GRID: List[Dict[str, Any]] = [
    # Q12 baseline — ungated roc=2.5% (identical to Q11 cell 2; control arm)
    {"roc_thr_pct": 2.5},
    # canonical trend-strength gate (literature default)
    {"roc_thr_pct": 2.5, "adx_min": 25.0},
    # looser / stricter gate — is the effect monotone in gate strength?
    {"roc_thr_pct": 2.5, "adx_min": 20.0},
    {"roc_thr_pct": 2.5, "adx_min": 30.0},
    # the regime effect must not depend on the observed-best threshold
    {"roc_thr_pct": 4.0, "adx_min": 25.0},
]


CVD_VWAP_GRID: List[Dict[str, Any]] = [
    # baseline — author's defaults (roc 7 bars, +-8%, cvd+avwap filters, 2R)
    {"roc_thr_pct": 8.0},
    # tighter trigger — 15m crypto bars move less than the author's daily
    {"roc_thr_pct": 4.0},
    # loosest — does the threshold matter at all?
    {"roc_thr_pct": 2.5},
    # ablation: drop the CVD filter (is the volume-anomaly gate real?)
    {"roc_thr_pct": 4.0, "use_cvd": False},
    # ablation: drop the AVWAP side filter
    {"roc_thr_pct": 4.0, "use_avwap": False},
]


def cvd_vwap_adx_family() -> Tuple[List[str], Callable, Dict[str, Any]]:
    """Q12 — Q11 momentum gated by ADX(14,15m) >= adx_min. Same harness."""
    tags, run_one, cfg = cvd_vwap_family()

    def tag_for(p: Dict[str, Any]) -> str:
        tag = f"roc={p['roc_thr_pct']}%"
        if p.get("adx_min", 0.0) > 0:
            tag += f" adx>={p['adx_min']:.0f}"
        return tag

    return [tag_for(p) for p in CVD_VWAP_ADX_GRID], run_one, cfg


def cvd_vwap_family() -> Tuple[List[str], Callable, Dict[str, Any]]:
    """Anchored Rolling CVDVWAP port — candle+volume only, 15m bars.

    Returns (tags, run_one, cfg). No db_specs — live bot.db covers the
    whole span (sl_n=200 warmup eats ~2d of 15m bars per window).
    """
    from scripts.research.backtest_vwap_trend_vs_fade import light_replay  # noqa: E402
    cfg, _fade, live_path, initial_capital, commission_pct, slippage_bps = _vwap_cfg()

    def tag_for(p: Dict[str, Any]) -> str:
        tag = f"roc={p['roc_thr_pct']}%"
        if not p.get("use_cvd", True):
            tag += " noCVD"
        if not p.get("use_avwap", True):
            tag += " noAVWAP"
        return tag

    def run_one(start: str, end: str, symbols: List[str],
                params: Dict[str, Any]) -> Dict[str, Any]:
        s_ms, e_ms = _window_ms(start, end)
        try:
            from src.data.database import Database
            db = Database(Path(live_path), read_only=True)
            trades_all: List[Dict[str, Any]] = []
            per_symbol: Dict[str, Dict[str, Any]] = {}
            for sym in symbols:
                strategy = _CVDVWAPStrategy(sym, params)
                res = light_replay(
                    db, strategy, [sym], s_ms, e_ms,
                    bar_tf="15m",
                    initial_capital=initial_capital,
                    commission_pct=commission_pct,
                    slippage_bps=slippage_bps,
                    intrabar_tf="1m",
                )
                trs = list(res.get("trades", []) or [])
                for t in trs:
                    t["trade_symbol"] = sym
                trades_all.extend(trs)
                per_symbol[sym] = {
                    "n_trades": len(trs),
                    "total_pnl_usd": round(
                        sum(float(t.get("pnl_usd", 0.0)) for t in trs), 2),
                }
        except Exception as exc:  # noqa: BLE001 — a failed cell must not kill the sweep
            return {"error": f"{type(exc).__name__}: {exc}",
                    "params": dict(params)}

        pnls = [float(t.get("pnl_usd", 0.0)) for t in trades_all]
        exits: Dict[str, Dict[str, float]] = {}
        for t in trades_all:
            r = str(t.get("exit_reason") or "unknown")
            exits.setdefault(r, {"n": 0, "pnl_usd": 0.0})
            exits[r]["n"] += 1
            exits[r]["pnl_usd"] += float(t.get("pnl_usd", 0.0))
        return {
            "params": dict(params),
            "n_trades": len(pnls),
            "total_pnl_usd": round(sum(pnls), 2),
            "gross_win_usd": round(sum(p for p in pnls if p > 0), 2),
            "gross_loss_usd": round(abs(sum(p for p in pnls if p < 0)), 2),
            "trade_pnls": [round(p, 2) for p in pnls],
            "trade_symbols": [str(t.get("trade_symbol") or t.get("symbol") or "")
                              for t in trades_all],
            "trades_summary": {
                k: {"n": int(v["n"]), "pnl_usd": round(v["pnl_usd"], 2)}
                for k, v in sorted(exits.items())
            },
            "trades": trades_all,
            "per_symbol": per_symbol,
            "cost_model": {"commission_pct": commission_pct,
                           "slippage_bps": slippage_bps},
            "sizing_convention": "per-symbol isolated capital (same for baseline and variants)",
        }

    tags = [tag_for(p) for p in CVD_VWAP_GRID]
    return tags, run_one, cfg


FAMILIES = {
    "flush_fade": flush_fade_family,
    "vwap_thresholds": vwap_thresholds_family,
    "iv_thresholds": iv_thresholds_family,
    "hype_vwap_refine": hype_vwap_refine_family,
    "vwap_exit_econ": vwap_exit_econ_family,
    "vwap_exhaustion": vwap_exhaustion_family,
    "vwap_deceleration": vwap_deceleration_family,
    "vwap_fade_oir_liq": vwap_fade_oir_liq_family,
    "sma_rebalance": sma_rebalance_family,
    "toptrader_fade": toptrader_fade_family,
    "cvd_vwap": cvd_vwap_family,
    "cvd_vwap_adx": cvd_vwap_adx_family,
}


# ---------------------------------------------------------------------------
# Sweep, artifacts, ledger
# ---------------------------------------------------------------------------

def select_cells(grid_len: int, spec: Optional[str]) -> List[int]:
    """Parse a --cells spec ("0,1,2") into validated grid indices.

    Index 0 is the baseline and is ALWAYS included; a cap session lists
    baseline + the selected variants. Returns a sorted, de-duplicated list.
    """
    if spec is None or not spec.strip():
        return list(range(grid_len))
    idx = sorted({int(x) for x in spec.split(",") if x.strip()})
    if not idx:
        raise ValueError("empty --cells spec")
    for i in idx:
        if not 0 <= i < grid_len:
            raise ValueError(f"cell index {i} out of range 0..{grid_len - 1}")
    if 0 not in idx:
        idx = [0] + idx  # baseline is not optional
    return idx


def sweep(family: str, start: str, end: str, symbols: List[str],
          split_days: int = 30, max_windows: Optional[int] = None,
          cell_spec: Optional[str] = None,
          log=None) -> Dict[str, Any]:
    """Run baseline + the selected grid cells across ALL non-overlapping windows."""
    from scripts.research.regime_router_a_b_test import split_windows  # noqa: E402

    factory = FAMILIES[family]()
    tags_all, run_one, _cfg = factory[0], factory[1], factory[2]
    # Optional 4th element: preregistered per-window DB seams (generic
    # multi-DB plans). sweep() resolves the plan for every window and RAISES
    # before any backtest if a window falls outside the seams — a planning
    # error must fail loud, never fall back silently to another DB.
    db_specs = factory[3] if len(factory) > 3 else None
    sel = select_cells(len(tags_all), cell_spec)
    tags = [tags_all[i] for i in sel]
    if family == "flush_fade":
        grid_params: List[Any] = [FLUSH_FADE_GRID[i] for i in sel]
    elif family == "vwap_thresholds":
        grid_params = [VWAP_THRESHOLDS_GRID[i] for i in sel]
    elif family == "iv_thresholds":
        grid_params = [IV_THRESHOLDS_GRID[i] for i in sel]
    elif family == "hype_vwap_refine":
        grid_params = [HYPE_VWAP_REFINE_GRID[i] for i in sel]
    elif family == "vwap_exit_econ":
        grid_params = [VWAP_EXIT_ECON_GRID[i] for i in sel]
    elif family == "vwap_exhaustion":
        grid_params = [VWAP_EXHAUSTION_GRID[i] for i in sel]
    elif family == "vwap_deceleration":
        grid_params = [VWAP_DECELERATION_GRID[i] for i in sel]
    elif family == "vwap_fade_oir_liq":
        grid_params = [VWAP_OIR_LIQ_GRID[i] for i in sel]
    elif family == "sma_rebalance":
        grid_params = [SMA_REBALANCE_GRID[i] for i in sel]
    elif family == "toptrader_fade":
        grid_params = [TOPTRADER_FADE_GRID[i] for i in sel]
    elif family == "cvd_vwap":
        grid_params = [CVD_VWAP_GRID[i] for i in sel]
    elif family == "cvd_vwap_adx":
        grid_params = [CVD_VWAP_ADX_GRID[i] for i in sel]
    else:  # generic families: params parallel to tags via sel
        grid_params = list(sel)
    windows = split_windows(start, end, split_days)
    if max_windows:
        windows = windows[:max_windows]
    if db_specs:
        plan = window_db_plan(db_specs, windows)
        uncovered = [w["end"] for w in plan if not w["db_path"]]
        if uncovered:
            raise ValueError(
                f"{family}: window(s) ending {uncovered} have no preregistered "
                f"DB seam — extend the family's window-db plan before running"
            )
    else:
        plan = None

    def sweep_tag(tag: str, params: Any) -> List[Dict[str, Any]]:
        cells: List[Dict[str, Any]] = []
        for w_start, w_end in windows:
            if log:
                log(f"  [{tag}] {w_start}..{w_end} ...")
            try:
                if isinstance(params, tuple):
                    delay, stopout = params
                    cell = run_one(w_start, w_end, symbols, delay, stopout)
                else:
                    cell = run_one(w_start, w_end, symbols, params)
            except Exception as exc:  # noqa: BLE001 — a failed cell must not kill the sweep
                cell = {"error": f"{type(exc).__name__}: {exc}"}
            cells.append(cell)
        return cells

    print(f"family={family} windows={len(windows)} cells={len(tags)} "
          f"span={start}..{end} split={split_days}d symbols={','.join(symbols)} "
          f"selection={tags}")

    baseline = sweep_tag(tags[0], grid_params[0])
    variants: Dict[str, List[Dict[str, Any]]] = {}
    for tag, params in zip(tags[1:], grid_params[1:]):
        variants[tag] = sweep_tag(tag, params)

    # Family-wise error control: the noise gate's per-cell alpha is
    # Bonferroni-scaled by the number of variant cells tested against the
    # shared baseline this run — N cells fishing one lucky window is the
    # exact false-positive this closes. Recorded on every result so the
    # ledger shows the effective bar each cell cleared.
    n_variants = max(1, len(tags) - 1)
    alpha_eff = NOISE_ALPHA / n_variants
    if n_variants > 1:
        log_fn = log or print
        log_fn(f"  family correction: Bonferroni alpha {NOISE_ALPHA}/"
               f"{n_variants} = {alpha_eff:.4f} per cell")

    results: List[Dict[str, Any]] = []
    for tag, cells in variants.items():
        verdict, reasons = decide(baseline, cells, noise_model=True,
                                  alpha=alpha_eff)
        noise = paired_bootstrap_noise_gate(baseline, cells, alpha=alpha_eff)
        # Per-symbol slices — the SAME paired sign-flip test restricted to
        # each symbol. Advisory only: they never feed decide(); the
        # cell-level verdict above is the only promotion gate.
        trade_pnls_by_symbol(baseline)
        trade_pnls_by_symbol(cells)
        sym_universe = sorted(
            {s for m in [c.get("trade_pnls_by_symbol") for c in baseline + cells]
             if isinstance(m, dict) for s in m}
        )
        sym_gates = [symbol_noise_gate(baseline, cells, s) for s in sym_universe]
        results.append({
            "tag": tag,
            "windows": windows,
            "baseline_cells": baseline,
            "variant_cells": cells,
            "deltas": delta_per_window(baseline, cells),
            "aggregate_baseline": aggregate(baseline),
            "aggregate_variant": aggregate(cells),
            "noise_gate": noise,
            "symbol_gates": sym_gates,
            "verdict": verdict,
            "reasons": reasons,
            "baseline_tag": tags[0],
            "alpha_eff": round(alpha_eff, 4),
            "n_family_variants": n_variants,
        })

    return {
        "family": family,
        "span": {"start": start, "end": end, "split_days": split_days},
        "symbols": symbols,
        "windows": windows,
        "window_dbs": plan,
        "baseline_tag": tags[0],
        "family_correction": {
            "method": "bonferroni",
            "base_alpha": NOISE_ALPHA,
            "n_variants": n_variants,
            "alpha_eff": round(alpha_eff, 4),
        },
        "results": results,
    }


def write_artifact(session: Dict[str, Any]) -> Path:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    path = ARTIFACT_DIR / f"{ts}_{session['family']}.json"
    path.write_text(json.dumps(session, indent=2, default=str), encoding="utf-8")
    return path


def summarize_candle_sources(cells: Sequence[Dict[str, Any]]) -> Optional[str]:
    """Collapse the per-symbol/per-timeframe ``candle_source`` maps a cell
    may carry (research_db vs live_bot_db fallback, see
    backtest_liquidation_catcher_real.py::_copy_candles) into one ledger
    line: which timeframes came from which DB across the whole variant.
    Returns ``None`` when no cell carries the field (older artifacts, or a
    family whose harness doesn't wire it) — never invents a source.
    """
    by_tf: Dict[str, set] = {}
    for c in cells:
        cs = c.get("candle_source")
        if not cs:
            continue
        for _sym, tfs in cs.items():
            for tf, source in tfs.items():
                by_tf.setdefault(tf, set()).add(source)
    if not by_tf:
        return None
    tf_order = ["1m", "5m", "15m", "1h"]
    by_source: Dict[str, List[str]] = {}
    for tf, sources in by_tf.items():
        label = "mixed" if len(sources) > 1 else next(iter(sources))
        by_source.setdefault(label, []).append(tf)
    parts = []
    for source, tfs in by_source.items():
        tfs_sorted = sorted(tfs, key=lambda t: tf_order.index(t) if t in tf_order else 99)
        parts.append(f"{source} ({','.join(tfs_sorted)})")
    return " / ".join(parts)


def experiment_block(result: Dict[str, Any], session: Dict[str, Any]) -> str:
    """One ledger block per variant — the audit line a human reads first."""
    span = session["span"]
    ab = result["aggregate_baseline"]
    av = result["aggregate_variant"]
    per_window = ", ".join(
        f"{w[0][:7]}({'+' if (d or 0) >= 0 else ''}{d if d is not None else 'n/e'})"
        for w, d in zip(result["windows"], result["deltas"])
    )
    hyp = {
        "stopout=OFF": "the fade needs the flush to revert; the stop-out exits on the same window that generated the signal — bypassing it removes the loop",
        "delay=": "a confirmation delay avoids entering at the flush extreme",
        "z=2.5+": "per-symbol thresholds: HYPE trades later and thinner, so its fade plausibly needs a wider 3.0σ band; a single 2.5σ threshold treats all listings as the same animal",
        "z=3.0 all": "a uniformly stricter band trades less everywhere and filters low-quality extensions at the cost of missed valid ones",
        "high_iv>": "the high_iv regime concentrates both strategies' edge (IV_PERCENTILE_REGIME_GATE / IV_HIGH_ONLY_AB_SPLIT); sweeping the cut tests how much of the bleed the implicit-vol signal removes — 63.3/66.7/70 = lower tercile/canonical/strict",
    }
    hyp_txt = next((v for k, v in hyp.items() if result["tag"].startswith(k)
                    or k in result["tag"]), "parameter variant")
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    base_tag = result.get("baseline_tag") or session.get("baseline_tag", "")
    lines = [
        f"### {ts} — {session['family']}/{result['tag']} — {result['verdict']}",
        f"- hypothesis: {hyp_txt}",
        f"- windows: {span['start']}..{span['end']} "
        f"({len(result['windows'])} windows of {span['split_days']}d, non-overlapping)",
        f"- baseline ({base_tag}): net={ab['pnl']} n={ab['n']} PF={ab['pf']}",
        f"- variant: net={av['pnl']} n={av['n']} PF={av['pf']}",
        f"- per-window delta: {per_window}",
    ]
    sg = [g for g in (result.get("symbol_gates") or []) if g.get("evaluated")]
    if sg:
        lines.append(
            "- symbol slices (ADVISORY — the cell verdict is the only gate): "
            + "; ".join(
                f"{g['symbol']} delta={g['observed_delta']:+.2f} "
                f"(n={g['n_variant']}, p={g['p_value']}, "
                f"{'beyond' if g['pass'] else 'within'} sign-flip null)"
                for g in sg
            )
        )
    candle_src = summarize_candle_sources(result.get("variant_cells") or [])
    if candle_src:
        lines.append(f"- candle source: {candle_src}")
    lines += [
        f"- reasons: {'; '.join(result['reasons'])}",
        f"- audit line: verdict DRAFTED by overnight_runner — advisory; "
        f"promotion only via shadow + watchdog recheck.",
        "",
    ]
    return "\n".join(lines)


def write_ledger(session: Dict[str, Any], artifact: Path) -> str:
    """Morning report on top + one block per experiment (append-only body)."""
    kept = [r for r in session["results"] if r["verdict"] == "KEEP"]
    incon = [r for r in session["results"] if r["verdict"] == "INCONCLUSIVE"]
    disc = [r for r in session["results"] if r["verdict"] == "DISCARD"]
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    report = [
        f"## Morning report — {ts} — family `{session['family']}`",
        "",
        f"- span: {session['span']['start']}..{session['span']['end']} "
        f"({len(session['windows'])} non-overlapping windows of "
        f"{session['span']['split_days']}d) · symbols: {', '.join(session['symbols'])}",
        f"- verdicts: {len(kept)} KEEP · {len(incon)} INCONCLUSIVE · {len(disc)} DISCARD",
        f"- artifact: `{artifact.relative_to(ROOT)}`",
    ]
    for r in kept:
        av = r["aggregate_variant"]
        report.append(
            f"- **KEEP → shadow candidate**: `{r['tag']}` net={av['pnl']} "
            f"n={av['n']} PF={av['pf']} — wire as shadow-only knob; watchdog "
            f"recheck at n>=30 before any enforcement decision."
        )
    for r in incon:
        av = r["aggregate_variant"]
        binding = r["reasons"][-1] if r["reasons"] else ""
        report.append(
            f"- INCONCLUSIVE: `{r['tag']}` net={av['pnl']} n={av['n']} "
            f"— {binding}"
        )
    report.append("")

    body = "\n".join(experiment_block(r, session) for r in session["results"])

    if not LEDGER_PATH.exists() and LEGACY_LEDGER_PATH.exists():
        # First write at the mounted location: carry the frozen repo ledger
        # blocks forward so the append-only chain never breaks (2026-12-19).
        old = LEGACY_LEDGER_PATH.read_text(encoding="utf-8")
    elif LEDGER_PATH.exists():
        old = LEDGER_PATH.read_text(encoding="utf-8")
    else:
        old = ""
    if old:
        # Strip a previous morning report (everything before the first real
        # '###' block) so the newest session lands on top and the history
        # stays blocks-only. Hunt AFTER the header's terminating '---': the
        # reference header embeds a worked example whose fenced lines also
        # begin with '### ' and must never be mistaken for a block start.
        term = old.find("\n---\n")
        searchable = old[term:] if term != -1 else old
        idx = searchable.find("\n### ")
        history = searchable[idx:] if idx != -1 else ""
    else:
        history = ""
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    LEDGER_PATH.write_text(
        LEDGER_HEADER + "\n".join(report) + "\n---\n" + body + history,
        encoding="utf-8",
    )
    return str(LEDGER_PATH)


def selftest() -> int:
    """Canned-result validation of decide()/report logic — no engine."""
    base = [{"total_pnl_usd": -50.0, "n_trades": 20, "gross_win_usd": 30, "gross_loss_usd": 80},
            {"total_pnl_usd": -10.0, "n_trades": 15, "gross_win_usd": 40, "gross_loss_usd": 50}]
    good = [{"total_pnl_usd": 5.0, "n_trades": 22, "gross_win_usd": 60, "gross_loss_usd": 55},
            {"total_pnl_usd": 8.0, "n_trades": 18, "gross_win_usd": 70, "gross_loss_usd": 62}]
    v, r = decide(base, good)
    assert v == "KEEP", (v, r)

    # Noise model (research_program.md: KEEP must reject the paired
    # window-level null, not just print a positive delta). The exact
    # sign-flip floor: K=3 all-positive gives p=2^-3=0.125 > alpha=0.10
    # (cannot pass), so the pass case below uses K=4 (p=2^-4=0.0625).
    base4 = base + base
    good4 = good + good
    # collapse the duplicates' n so aggregates stay honest
    base4 = [dict(base[0]), base[1],
             {"total_pnl_usd": -20.0, "n_trades": 12,
              "gross_win_usd": 25, "gross_loss_usd": 45},
             {"total_pnl_usd": -5.0, "n_trades": 10,
              "gross_win_usd": 20, "gross_loss_usd": 25}]
    good4 = [good[0], good[1],
             {"total_pnl_usd": 15.0, "n_trades": 14,
              "gross_win_usd": 65, "gross_loss_usd": 50},
             {"total_pnl_usd": 12.0, "n_trades": 11,
              "gross_win_usd": 60, "gross_loss_usd": 48}]

    def pnl_list(c: Dict[str, Any], offset: float) -> List[float]:
        return [x * 10.0 + offset for x in range(int(c["n_trades"]))]

    base_t = [{**c, "trade_pnls": pnl_list(c, 0.0)} for c in base4]
    good_t = [{**c, "trade_pnls": pnl_list(c, 500.0)} for c in good4]
    v, r = decide(base_t, good_t, noise_model=True)
    assert v == "KEEP" and any("noise gate" in x and "p=0.0625" in x for x in r), (v, r)
    # One window pair where the variant LOSES to the baseline: p doubles to
    # 0.125 > alpha — the same edge no longer clears the noise gate.
    mixed = [dict(good_t[0], trade_pnls=pnl_list(good4[0], 500.0)),
             dict(good_t[1], trade_pnls=pnl_list(good4[1], 500.0)),
             dict(good_t[2], trade_pnls=pnl_list(good4[2], 500.0)),
             dict(good_t[3], trade_pnls=pnl_list(good4[3], -400.0))]
    v, r = decide(base_t, mixed, noise_model=True)
    assert v == "INCONCLUSIVE" and any("noise" in x for x in r), (v, r)
    legacy = [dict(c) for c in good]  # no trade_pnls — gate must skip, not crash
    v, r = decide(base, legacy, noise_model=True)
    assert v == "KEEP" and any("skipped" in x for x in r), (v, r)

    underpowered = [dict(c, n_trades=8) for c in good]
    v, _ = decide(base, underpowered)
    assert v == "INCONCLUSIVE", v

    catastro = [dict(good[0], total_pnl_usd=-150.0), good[1]]
    v, r = decide(base, catastro)
    assert v == "DISCARD" and any("catastrophic" in x for x in r), (v, r)

    failed = [{"error": "boom"}, good[1]]
    v, r = decide(base, failed)
    assert v == "INCONCLUSIVE" and any("valid window" in x for x in r), (v, r)

    mixed = [{"total_pnl_usd": 8.0, "n_trades": 35, "gross_win_usd": 60, "gross_loss_usd": 52},
             {"total_pnl_usd": -60.0, "n_trades": 35, "gross_win_usd": 100, "gross_loss_usd": 160}]
    v, _ = decide(base, mixed)
    assert v == "DISCARD", v  # 1/2 improved, PF<1 — no majority

    session = {"family": "flush_fade", "span": {"start": "2026-05-18", "end": "2026-08-07",
               "split_days": 30}, "symbols": ["BTC", "ETH"],
               "windows": [("2026-05-18", "2026-06-16"), ("2026-06-17", "2026-07-16")],
               "baseline_tag": "delay=0 stopout=ON"}
    result = {"tag": "delay=0 stopout=OFF", "windows": session["windows"],
              "baseline_cells": base, "variant_cells": good,
              "deltas": delta_per_window(base, good),
              "aggregate_baseline": aggregate(base), "aggregate_variant": aggregate(good),
              "verdict": "KEEP", "reasons": ["test"]}
    blk = experiment_block(result, session)
    assert "KEEP" in blk and "audit line" in blk and "per-window delta" in blk
    print("selftest OK:", v, "|", "; ".join(r))
    return 0


def summarize(session: Dict[str, Any], artifact: Path, ledger: Path) -> str:
    """One compact line per variant — the cron log / notifier surface.

    The runner's normal output block stays human-first; this is the compact
    echo the nightly wrapper captures into its status file (and the only
    thing a scheduled task needs to read at a glance).
    """
    lines = [f"overnight: family={session['family']} "
             f"span={session['span']['start']}..{session['span']['end']} "
             f"windows={len(session['windows'])}K",
             f"ledger: {ledger}",
             f"artifact: {artifact}"]
    for r in session["results"]:
        av, ab = r["aggregate_variant"], r["aggregate_baseline"]
        lines.append(
            f"  {r['tag']}: net={av['pnl']:.2f} n={av['n']} "
            f"PF={av['pf']:.3f} vs base {ab['pnl']:.2f} -> {r['verdict']}"
        )
    return "\n".join(lines)


def main() -> int:
    # Cell tags carry sigma ("z=3.5σ"). With stdout redirected to a file
    # Windows picks cp1252 and printing one raises UnicodeEncodeError, killing
    # the session (2026-09-10). Force UTF-8 when the stream supports it;
    # pytest's capture object does not, hence the guard.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--family", choices=sorted(FAMILIES), default=None)
    ap.add_argument("--start", default="2026-05-18")
    ap.add_argument("--end", default="2026-08-07")
    ap.add_argument("--symbols", default="BTC,ETH")
    ap.add_argument("--split-days", type=int, default=30)
    ap.add_argument("--max-windows", type=int, default=None,
                    help="cap windows (smoke runs); default = all in span")
    ap.add_argument("--cells", default=None,
                    help="comma-separated grid indices to run; 0 is the "
                         "baseline and is always included (default: all)")
    ap.add_argument("--selftest", action="store_true",
                    help="validate verdict/report logic on canned results, no backtests")
    ap.add_argument("--summary", action="store_true",
                    help="compact one-line-per-variant output (cron/scheduled use)")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if not args.family:
        ap.error("--family is required (or use --selftest)")

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]

    # Coverage-gated span (Night 3 reopen path): ``--start dvol --end dvol``
    # derives the sweep span from the persisted DVOL coverage — no manual
    # date arithmetic at reopen time. If the coverage cannot produce the
    # K=4 noise-gate floor yet, the session is BLOCKED (exit 0 with the
    # reason in the summary) — the nightly wrapper records the verdict and
    # tries again tomorrow.
    if args.start == "dvol" or args.end == "dvol":
        start, end = dvol_coverage_span()
        blocked = dvol_gate_blocked_reason(start, end, args.split_days)
        if blocked:
            print(f"-> BLOCKED ({blocked})")
            return 0
        print(f"[dvol span] coverage {start}..{end} -> "
              f"K={coverage_window_count(start, end, args.split_days)} "
              f"windows", flush=True)
    else:
        start, end = args.start, args.end

    session = sweep(args.family, start, end, symbols,
                    split_days=args.split_days, max_windows=args.max_windows,
                    cell_spec=args.cells,
                    log=lambda m: print(m, flush=True))
    artifact = write_artifact(session)
    ledger = write_ledger(session, artifact)

    if args.summary:
        print(summarize(session, artifact, ledger))
        return 0

    print("\n" + "=" * 78)
    for r in session["results"]:
        av, ab = r["aggregate_variant"], r["aggregate_baseline"]
        print(f"  {r['tag']:32} net={av['pnl']:>9.2f} n={av['n']:>3} "
              f"PF={av['pf']:.2f} | baseline net={ab['pnl']:>9.2f} -> {r['verdict']}")
    print("=" * 78)
    print(f"artifact: {artifact}")
    print(f"ledger  : {ledger}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
