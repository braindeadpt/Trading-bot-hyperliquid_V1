"""M5 backtest tool — deterministic simulation of a spec over recorded data.

This is OUR code, part of the closed tool list: the agent picks spec +
window, never the simulation logic. Same execution contract as the live
paper ledger (frozen prereg §3):
- 1 000 USD notional per trade, one open position per coin;
- entry slippage 0.020 % against the position, taker 0.045 %/side;
- SL/TP scanned on closed 1m candles with the frozen conservative rule
  (SL+TP in the same minute counts SL); time exit at the close of the
  minute completing the spec's hold;
- funding: HL hourly rate (hl_rate_8h_pct / 8) at each UTC hour boundary
  crossed open, long pays positive — same rule as the live daemon.

Declared approximation (recorded in every result): live entries fill at
the recorder's allMids capture within 60 s of the decision; the backtest
fills at the close of the last closed 1m candle at or before the decision
instant. Before the recorder existed (2026-12-18) there is no other
faithful mid — this proxy is within the same 60-second envelope.

Funding uses the LF carry rows, which only exist since recording began;
windows before that accrue zero funding and the result says so.
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional, Tuple

from ..paper import entry_fill_price, exit_fill_price, fee_usd, gross_pnl
from ..models import NOTIONAL_USD
from .features import MemoryFeatureSource, compute_features
from .spec import decide_direction

logger = logging.getLogger(__name__)

MINUTE_MS = 60_000
HOUR_MS = 3_600_000


def _funding_usd(source: MemoryFeatureSource, coin: str, side: str,
                 entry_ts_ms: int, exit_ts_ms: int) -> Tuple[float, int]:
    """Funding over the hold with the live rule. Returns (usd, n_events).
    Positive = cost to the position. Zero with a diagnostic when no carry
    rows exist — never invented rates."""
    rows = source.carry_rows.get(coin, [])
    if not rows:
        return 0.0, 0
    total = 0.0
    n = 0
    boundary = (entry_ts_ms // HOUR_MS) * HOUR_MS + HOUR_MS
    import bisect as _bisect
    ts_list = [r[0] for r in rows]
    while boundary <= exit_ts_ms:
        idx = _bisect.bisect_right(ts_list, boundary) - 1
        rate_8h = None
        if idx >= 0:
            exchanges = rows[idx][2].get("exchanges")
            if isinstance(exchanges, list):
                for entry in exchanges:
                    if isinstance(entry, dict) and entry.get("exchange") == "Hyperliquid":
                        val = entry.get("rate_8h_pct")
                        if isinstance(val, (int, float)) and not isinstance(val, bool):
                            rate_8h = float(val)
                        break
        if rate_8h is not None:
            sign = 1.0 if side == "long" else -1.0
            total += sign * NOTIONAL_USD * (rate_8h / 8.0) / 100.0
            n += 1
        boundary += HOUR_MS
    return total, n


def _scan_exit_incremental(position: Dict[str, Any], candle: Tuple[int, float, float, float, float, float]
                           ) -> Optional[Tuple[str, float]]:
    """One-candle exit test. Returns (reason, level_price) when hit."""
    ts, _o, high, low, close, _v = candle
    side = position["side"]
    sl = position["sl_price"]
    tp = position["tp_price"]
    hit_sl = (low <= sl) if side == "long" else (high >= sl)
    hit_tp = (high >= tp) if side == "long" else (low <= tp)
    if hit_sl:
        return "sl", sl  # SL+TP same minute counts SL — frozen conservative
    if hit_tp:
        return "tp", tp
    if ts + MINUTE_MS >= position["deadline_ms"]:
        return "time", close
    return None


def run_backtest(source: MemoryFeatureSource, spec: Dict[str, Any],
                 start_ms: int, end_ms: int) -> Dict[str, Any]:
    """Simulate ``spec`` over [start_ms, end_ms). Pure/in-memory, deterministic.

    Returns metrics + every trade + coverage/pitfall diagnostics. Never
    raises on data gaps — they are counted, not hidden.
    """
    cadence_ms = int(spec["cadence_minutes"]) * MINUTE_MS
    exits = spec["exit"]
    hold_ms = int(exits["hold_hours"] * HOUR_MS)
    coins = list(spec["coins"])
    trades: List[Dict[str, Any]] = []
    grid_slots = 0
    slots_features_ok = 0
    slots_conflict = 0
    slots_no_data = 0

    for coin in coins:
        rows = source.candle_rows.get(coin, [])
        if not rows:
            slots_no_data += 1
            continue
        cts = [c[0] for c in rows]
        import bisect as _bisect
        position: Optional[Dict[str, Any]] = None
        cursor = 0  # candles already scanned for the open position

        t = (start_ms // cadence_ms) * cadence_ms
        if t < start_ms:
            t += cadence_ms
        while t < end_ms:
            grid_slots += 1
            # advance over candles closed at or before t
            closed_upto = _bisect.bisect_right(cts, t - MINUTE_MS)
            # 1) manage open position first — exits never wait for entries
            if position is not None:
                event: Optional[Tuple[str, float, int]] = None
                i = cursor
                while i < closed_upto:
                    hit = _scan_exit_incremental(position, rows[i])
                    if hit is not None:
                        event = (hit[0], hit[1], rows[i][0])
                        i += 1
                        break
                    i += 1
                cursor = i
                if event is not None:
                    reason, level, candle_ts = event
                    exit_ts = candle_ts + MINUTE_MS
                    fill = exit_fill_price(level, position["side"])
                    qty = position["qty"]
                    funding, n_funding = _funding_usd(
                        source, coin, position["side"],
                        position["entry_ts_ms"], exit_ts)
                    exit_fee = fee_usd(qty * fill)
                    pnl_gross = gross_pnl(position["side"], qty,
                                          position["entry_price"], fill)
                    pnl_net = (pnl_gross - position["entry_fee_usd"]
                               - exit_fee - funding)
                    trades.append({
                        "coin": coin, "side": position["side"],
                        "entry_ts_ms": position["entry_ts_ms"],
                        "exit_ts_ms": exit_ts,
                        "entry_price": position["entry_price"],
                        "exit_price": fill, "exit_reason": reason,
                        "qty": qty, "pnl_gross_usd": pnl_gross,
                        "pnl_net_usd": pnl_net,
                        "funding_usd": funding, "n_funding_events": n_funding,
                        "duration_min": (exit_ts - position["entry_ts_ms"]) / MINUTE_MS,
                    })
                    position = None

            # 2) entries on the cadence grid, only when flat
            if position is None:
                feats = compute_features(source, coin, t)
                needed = {c["feature"]
                          for side in (spec.get("entries") or {}).values()
                          for c in (side or {}).get("conditions", [])}
                if not needed:
                    continue
                available = sum(1 for f in needed if feats.get(f) is not None)
                if available == len(needed):
                    slots_features_ok += 1
                direction, cause = decide_direction(spec, feats)
                if cause == "conflict_both_sides":
                    slots_conflict += 1
                if direction is not None:
                    # entry mid proxy: close of the last closed minute <= t
                    idx = _bisect.bisect_right(cts, t - MINUTE_MS) - 1
                    if idx >= 0:
                        proxy_mid = rows[idx][4]
                        if proxy_mid > 0 and math.isfinite(proxy_mid):
                            fill = entry_fill_price(proxy_mid, direction)
                            position = {
                                "side": direction, "qty": NOTIONAL_USD / fill,
                                "entry_ts_ms": t, "entry_price": fill,
                                "entry_fee_usd": fee_usd(NOTIONAL_USD),
                                "sl_price": fill * (1 - exits["sl_pct"] / 100.0) if direction == "long"
                                else fill * (1 + exits["sl_pct"] / 100.0),
                                "tp_price": fill * (1 + exits["tp_pct"] / 100.0) if direction == "long"
                                else fill * (1 - exits["tp_pct"] / 100.0),
                                "deadline_ms": t + hold_ms,
                            }
                            cursor = idx  # scan resumes at the entry minute (post-entry)
            t += cadence_ms

        # end of window: force-close the still-open position at the last
        # close — flagged, counted, never hidden
        if position is not None:
            idx = _bisect.bisect_right(cts, end_ms - MINUTE_MS) - 1
            if idx >= 0:
                exit_ts = end_ms
                fill = exit_fill_price(rows[idx][4], position["side"])
                qty = position["qty"]
                funding, n_funding = _funding_usd(
                    source, coin, position["side"],
                    position["entry_ts_ms"], exit_ts)
                exit_fee = fee_usd(qty * fill)
                pnl_gross = gross_pnl(position["side"], qty,
                                      position["entry_price"], fill)
                trades.append({
                    "coin": coin, "side": position["side"],
                    "entry_ts_ms": position["entry_ts_ms"],
                    "exit_ts_ms": exit_ts,
                    "entry_price": position["entry_price"],
                    "exit_price": fill, "exit_reason": "end_of_window",
                    "qty": qty, "pnl_gross_usd": pnl_gross,
                    "pnl_net_usd": pnl_gross - position["entry_fee_usd"] - exit_fee - funding,
                    "funding_usd": funding, "n_funding_events": n_funding,
                    "duration_min": (exit_ts - position["entry_ts_ms"]) / MINUTE_MS,
                })

    wins = sum(t["pnl_net_usd"] for t in trades if t["pnl_net_usd"] > 0)
    losses = sum(t["pnl_net_usd"] for t in trades if t["pnl_net_usd"] < 0)
    pf = (wins / abs(losses)) if losses < 0 else None
    n = len(trades)
    total_net = sum(t["pnl_net_usd"] for t in trades)
    durations = sorted(t["duration_min"] for t in trades)
    return {
        "window": {"start_ms": int(start_ms), "end_ms": int(end_ms)},
        "spec_name": spec.get("name"),
        "coins": coins,
        "n_trades": n,
        "n_end_of_window": sum(1 for t in trades if t["exit_reason"] == "end_of_window"),
        "pf_net": pf,
        "total_net_usd": total_net,
        "win_rate": (sum(1 for t in trades if t["pnl_net_usd"] > 0) / n) if n else None,
        "avg_duration_min": (sum(durations) / n) if n else None,
        "duration_min_p50": durations[n // 2] if n else None,
        "grid_slots": grid_slots,
        "slots_features_complete": slots_features_ok,
        "slots_conflict": slots_conflict,
        "coins_without_candles": slots_no_data,
        "exit_reasons": {r: sum(1 for t in trades if t["exit_reason"] == r)
                         for r in ("sl", "tp", "time", "end_of_window")},
        "costs": {
            "notional_usd": NOTIONAL_USD,
            "slippage_pct_per_side": 0.020,
            "taker_fee_pct_per_side": 0.045,
            "funding": "HL hourly = hl_rate_8h_pct/8 at UTC hour boundaries"
                       " crossed open; zero where no carry rows exist",
        },
        "entry_price_proxy": "close of last closed 1m candle <= decision"
                             " instant (live uses recorder allMids <60s)",
        "conservative_rule": "SL+TP inside the same minute counts SL",
        "trades": trades,
    }


PITFALL_KEYS = (
    "look_ahead", "survivorship", "costs", "multiple_testing", "overfitting",
)


def validate_pitfalls(raw: Any) -> Tuple[Dict[str, str], List[str]]:
    """The pitfalls checklist every propose_spec must carry (plan §FASE 6
    item 6b — RitOnchain/awesome-claude-trading backtesting/checklist.md).
    Each key needs a non-empty written answer; the tool records it verbatim.
    Returns (checklist, causes)."""
    causes: List[str] = []
    out: Dict[str, str] = {}
    if not isinstance(raw, dict):
        return {}, ["pitfalls_not_an_object"]
    for key in PITFALL_KEYS:
        value = raw.get(key)
        if not isinstance(value, str) or len(value.strip()) < 12:
            causes.append(f"pitfall_{key}_missing_or_thin")
        else:
            out[key] = value.strip()[:2000]
    extra = set(raw.keys()) - set(PITFALL_KEYS)
    if extra:
        causes.append(f"pitfalls_unknown_keys:{sorted(extra)}")
    return out, causes
