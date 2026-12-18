"""Liquidate.Fun theta calibration — frozen prereg §7.3, letter by letter.

Pure logic over the recorded signal series. The rule is fixed a priori;
this module only executes it:

1. W = the first 7 complete UTC days with usable collection (min 3 when
   fewer exist). A day is usable for a model/coin when >= 80% of the
   expected endpoint cycles exist, fresh and alert-free — 144 cycles/day
   for snapshot (M2), 96/day for hl_orders (M1).
2. Permitted data: the S1/S2 series, timestamps, freshness and alerts
   only. No returns, no PnL, nothing about trades.
3. theta1[coin] and theta2[coin] calibrated separately.
4. Candidates: zero plus every distinct positive observed |S| in W.
5. Return-free rate simulation: walk the decision grid in time order;
   when S != 0 and |S| >= theta and the symbol is not blocked, count one
   entry; each entry blocks the symbol for 4h. Rate = entries / usable
   days in W.
6. Target ~1–2 entries/coin/day: pick the candidate whose rate is
   closest to 1.5 inside [1, 2]; ties break to the LARGER theta. When no
   candidate lands in [1, 2], pick the one closest to the interval;
   ties break to the larger theta.
7. The caller writes the amendment — this module never touches the prereg.

Shared by the calibration script (scripts/research/liquidatefun_calibrate.py)
and the dashboard card (collection progress), so the two never disagree.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

USABLE_DAY_MIN_COVERAGE = 0.80
EXPECTED_SNAPSHOT_CYCLES = 144   # per coin per day — snapshot/M2
EXPECTED_HL_ORDERS_CYCLES = 96   # per coin per day — hl_orders/M1
WINDOW_DAYS = 7
MIN_WINDOW_DAYS = 3
BLOCK_HOURS = 4.0
TARGET_RATE = 1.5
RATE_BAND = (1.0, 2.0)

# decision grid step for the rate simulation — the prereg's 5-minute grid
GRID_STEP_MS = 5 * 60_000
BLOCK_MS = int(BLOCK_HOURS * 3_600_000)
_MS_DAY = 86_400_000


def _day_of(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, timezone.utc).strftime("%Y-%m-%d")


@dataclass(frozen=True)
class DayCoverage:
    day: str
    expected: int
    present: int
    usable_cycles: int
    coverage: float
    usable: bool


@dataclass
class ModelCalibration:
    model: str                       # "M1" | "M2"
    coin: str
    window_days: List[str] = field(default_factory=list)
    usable_days: List[str] = field(default_factory=list)
    coverage_by_day: Dict[str, float] = field(default_factory=dict)
    theta: Optional[float] = None
    rate_per_day: Optional[float] = None
    entries_simulated: int = 0
    n_candidates: int = 0
    status: str = "insufficient_data"   # calibrated | insufficient_data
    detail: str = ""


# ---------------------------------------------------------------------------
# Coverage — which days are usable
# ---------------------------------------------------------------------------

def day_coverages(rows: List[Tuple[int, int]], expected: int) -> List[DayCoverage]:
    """Per-day coverage from (ts_ms, usable_flag) cycle rows.

    Only COMPLETE UTC days are usable windows (§7.3: "dias UTC completos") —
    a day whose last expected grid slot is in the future is partial and is
    reported but never counted in W. The caller decides completeness via
    ``now_ms``; rows carry only what was collected.
    """
    by_day: Dict[str, List[int]] = {}
    for ts_ms, usable in sorted(rows):
        by_day.setdefault(_day_of(ts_ms), []).append(usable)
    out: List[DayCoverage] = []
    for day, flags in sorted(by_day.items()):
        present = len(flags)
        good = sum(1 for f in flags if f)
        coverage = good / expected if expected else 0.0
        out.append(DayCoverage(
            day=day, expected=expected, present=present,
            usable_cycles=good, coverage=round(coverage, 4),
            usable=coverage >= USABLE_DAY_MIN_COVERAGE))
    return out


def select_window(coverages: List[DayCoverage],
                  now_ms: int) -> Tuple[List[str], List[str]]:
    """W = first 7 COMPLETE usable days (min 3 when fewer exist).

    Returns (window_days, usable_days_within_window). A complete day is one
    whose final grid slot already passed. Days that fail the 80% bar stay
    visible in the report but outside the usable count — §7.3 registers
    exclusions in the amendment.
    """
    today = _day_of(now_ms)
    complete = [c for c in coverages if c.day < today]
    window = complete[:WINDOW_DAYS]
    if len(complete) < WINDOW_DAYS and len(complete) >= MIN_WINDOW_DAYS:
        window = complete  # fewer than 7 complete days: use all, min 3
    usable = [c.day for c in window if c.usable]
    return [c.day for c in window], usable


# ---------------------------------------------------------------------------
# Rate simulation — no returns, ever
# ---------------------------------------------------------------------------

def simulate_entries(series: List[Tuple[int, float]], theta: float) -> int:
    """Count entries the threshold would have fired, with the 4h block.

    The grid is the series' own observation timestamps in time order —
    every stored signal evaluation is a potential decision point. An entry
    requires S != 0, |S| >= theta and no active block; each entry blocks
    the symbol for BLOCK_MS. SL/TP/PnL are never simulated (§7.3.5).
    """
    entries = 0
    blocked_until = -1
    for ts_ms, value in sorted(series):
        if value is None or value == 0:
            continue
        if abs(value) < theta:
            continue
        if ts_ms < blocked_until:
            continue
        entries += 1
        blocked_until = ts_ms + BLOCK_MS
    return entries


def pick_theta(series: List[Tuple[int, float]], n_usable_days: int) -> Tuple[
        Optional[float], Optional[float], int, int]:
    """The fixed selection rule. Returns (theta, rate, entries, n_candidates)."""
    if n_usable_days <= 0:
        return None, None, 0, 0
    positives = {abs(v) for _t, v in series if v is not None and v != 0}
    if not positives:
        # zero positive observations = zero evidence — never "calibrate"
        # the trivial theta 0.0 that would fire on every future twitch
        return None, None, 0, 1
    candidates = sorted({0.0} | positives)
    scored = []
    for theta in candidates:
        entries = simulate_entries(series, theta)
        rate = entries / n_usable_days
        scored.append((theta, rate, entries))
    in_band = [s for s in scored if RATE_BAND[0] <= s[1] <= RATE_BAND[1]]
    if in_band:
        # closest to 1.5 inside [1,2]; ties -> larger theta
        best_dist = min(abs(s[1] - TARGET_RATE) for s in in_band)
        tied = [s for s in in_band if abs(abs(s[1] - TARGET_RATE) - best_dist) < 1e-12]
        chosen = max(tied, key=lambda s: s[0])
    else:
        # closest to the interval; ties -> larger theta
        def dist_to_band(rate: float) -> float:
            if rate < RATE_BAND[0]:
                return RATE_BAND[0] - rate
            if rate > RATE_BAND[1]:
                return rate - RATE_BAND[1]
            return 0.0
        best_dist = min(dist_to_band(s[1]) for s in scored)
        tied = [s for s in scored if abs(dist_to_band(s[1]) - best_dist) < 1e-12]
        chosen = max(tied, key=lambda s: s[0])
    return chosen[0], round(chosen[1], 4), chosen[2], len(candidates)


# ---------------------------------------------------------------------------
# Database read (read-only) — shared by script and dashboard
# ---------------------------------------------------------------------------

_MODEL_TABLE = {"M1": ("hl_orders_cycles", EXPECTED_HL_ORDERS_CYCLES, "s1"),
                "M2": ("snapshot_cycles", EXPECTED_SNAPSHOT_CYCLES, "s2")}


def load_calibration_inputs(db_path: Path, now_ms: int) -> Dict[str, Any]:
    """Read-only extraction of everything the calibration needs.

    Per model/coin: coverage rows from the endpoint cycle tables (a cycle
    counts as usable when ok=1 AND alerts_json is empty-list AND fresh per
    the prereg §2 limits — snapshot <= 15 min, hl_orders <= 30 min) plus the
    signal series inside W.
    """
    out: Dict[str, Any] = {"models": {}, "error": None}
    if not Path(db_path).exists():
        out["error"] = "db ausente"
        return out
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=6.0)
        con.row_factory = sqlite3.Row
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"db ilegível: {type(exc).__name__}"
        return out
    max_age = {"M1": 1800.0, "M2": 900.0}  # §2 freshness limits, seconds
    try:
        for model, (table, expected, sig_col) in _MODEL_TABLE.items():
            for coin in ("BTC", "ETH", "SOL"):
                rows = con.execute(
                    f"SELECT ts_fetch_ms, ok, alerts_json, age_s FROM {table}"
                    f" WHERE coin=? ORDER BY ts_fetch_ms", (coin,)).fetchall()
                coverage_rows = []
                for r in rows:
                    alerts = r["alerts_json"] not in (None, "[]", "")
                    fresh = r["age_s"] is not None and r["age_s"] <= max_age[model]
                    usable = bool(r["ok"]) and not alerts and fresh
                    coverage_rows.append((int(r["ts_fetch_ms"]), 1 if usable else 0))
                sig_rows = con.execute(
                    f"SELECT ts_ms, {sig_col} v FROM signals"
                    f" WHERE coin=? AND {sig_col} IS NOT NULL ORDER BY ts_ms",
                    (coin,)).fetchall()
                series = [(int(s["ts_ms"]), float(s["v"])) for s in sig_rows]
                out["models"].setdefault(model, {})[coin] = {
                    "coverage_rows": coverage_rows, "series": series,
                    "expected": expected}
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"leitura falhou: {type(exc).__name__}: {exc}"
    finally:
        con.close()
    return out


def calibrate(inputs: Dict[str, Any], now_ms: int) -> Dict[str, ModelCalibration]:
    """Run the fixed rule over the extracted inputs.

    Keys are "M1:BTC" style. A model/coin with fewer than MIN_WINDOW_DAYS
    complete days or zero usable days stays ``insufficient_data`` — the
    prereg forbids improvising another threshold.
    """
    results: Dict[str, ModelCalibration] = {}
    for model, per_coin in inputs.get("models", {}).items():
        for coin, data in per_coin.items():
            cal = ModelCalibration(model=model, coin=coin)
            coverages = day_coverages(data["coverage_rows"], data["expected"])
            window, usable = select_window(coverages, now_ms)
            cal.window_days = window
            cal.usable_days = usable
            cal.coverage_by_day = {c.day: c.coverage for c in coverages}
            if len(window) < MIN_WINDOW_DAYS:
                cal.detail = f"só {len(window)} dias completos (< {MIN_WINDOW_DAYS})"
                results[f"{model}:{coin}"] = cal
                continue
            if not usable:
                cal.detail = "zero dias utilizáveis na janela"
                results[f"{model}:{coin}"] = cal
                continue
            # series restricted to usable days inside W — §7.3.2 permits
            # only what was collected in W, and unusable days are excluded
            usable_set = set(usable)
            series = [(t, v) for t, v in data["series"] if _day_of(t) in usable_set]
            theta, rate, entries, n_cand = pick_theta(series, len(usable))
            cal.theta = theta
            cal.rate_per_day = rate
            cal.entries_simulated = entries
            cal.n_candidates = n_cand
            if theta is None:
                cal.detail = "sem candidatos (série vazia nos dias utilizáveis)"
            else:
                cal.status = "calibrated"
                in_band = rate is not None and RATE_BAND[0] <= rate <= RATE_BAND[1]
                cal.detail = ("dentro de [1,2]" if in_band
                              else "fora de [1,2] — desvio a declarar na emenda")
            results[f"{model}:{coin}"] = cal
    return results


def progress_snapshot(db_path: Path, now_ms: int) -> Dict[str, Any]:
    """Lightweight card-facing summary: usable days X/7 per model/coin +
    coverage by day. Read-only; degrades to error payload, never zeros."""
    inputs = load_calibration_inputs(db_path, now_ms)
    if inputs.get("error"):
        return {"error": inputs["error"]}
    results = calibrate(inputs, now_ms)
    out: Dict[str, Any] = {"models": {}}
    for key, cal in results.items():
        model = cal.model
        entry = out["models"].setdefault(model, {"coins": {}, "usable_max": 0})
        entry["coins"][cal.coin] = {
            "window_days": len(cal.window_days),
            "usable_days": len(cal.usable_days),
            "coverage_by_day": cal.coverage_by_day,
            "status": cal.status,
        }
        entry["usable_max"] = max(entry["usable_max"], len(cal.usable_days))
    return out
