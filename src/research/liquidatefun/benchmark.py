"""Liquidate.Fun random benchmarks B1/B2 + Emenda 2/3 verdicts.

B1 (direction control): each replica copies the real trades one-for-one —
same symbol, entry timestamp and entry mid — but flips a fair coin for the
direction. It isolates directional selection.

B2 (timing control): each replica keeps every trade's symbol, side and exit
parameters, but draws the entry instant at random inside the experiment window
on the model's valid cadence grid. The long/short mixture is therefore exactly
the real book's mixture; what changes is WHEN those same trades are taken.
Both benchmarks replay SL/TP intrabar and the maximum hold from the replica's
own entry through the paper ledger's shared ``scan_exit`` — SL wins same-minute
ties — with the same slippage, taker fees and real funding as the paper ledger.
M5 uses the SL/TP/hold frozen into each trade by the spec active at entry.

Verdict (owner directive 2026-12-19; formal text due in Emenda 3):
CANDIDATO requires net PF strictly above B1 p99 AND strictly above B2 p95,
plus n_indep >= 30 and PF > 1. FAIL when powered but either bar fails;
INCONCLUSIVO below 30 independent trades.

Deterministic: replica RNGs are seeded from the hash of model + trade set +
window. The same book always yields the same distribution — auditable, no
re-rolling until a number pleases.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import logging
import math
import random
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    COINS,
    EXPERIMENT_START_PATH,
    NOTIONAL_USD,
    STOP_LOSS_PCT,
    TAKE_PROFIT_PCT,
    TIME_EXIT_H,
    experiment_window_end_ms,
    parse_window_end_ms,
)
from .paper import (
    PaperLedger,
    canonical_candle_rows,
    entry_fill_price,
    exit_fill_price,
    fee_usd,
    first_scan_minute,
    gross_pnl,
    scan_exit,
    stop_price,
    take_profit_price,
)
from .m5.backtest import _funding_usd
from .m5.features import MemoryFeatureSource, _parse_iso_ms

logger = logging.getLogger(__name__)

MINUTE_MS = 60_000
HOUR_MS = 3_600_000
N_REPLICAS = 1000
PRICE_LOOKBACK_MIN = 5
MIN_N_INDEP = 30

# Owner directive 2026-12-27: an exit without a price is excluded from its
# replica (never invented PnL) and counted in n_unresolved_replays. The
# verdict only blocks when the unresolved share of ALL requested replays
# (replicas x trades) in one control exceeds this fraction — exactly at it
# the verdict proceeds. Below it, one missing candle or one sub-minute
# agent close cannot hold the whole verdict hostage.
MAX_UNRESOLVED_REPLAY_FRACTION = 0.05

# Valid entry grids. M3 evaluates only at the first 5-minute cycle after the
# UTC hour; M4 is a 15-minute agent slot; M1/M2 use the base 5-minute grid.
# M5 specs carry their own cadence (multiple of 5); 5 is the conservative
# fallback when an old trade's spec hash is unavailable.
_MODEL_CADENCE_MIN = {"M1": 5, "M2": 5, "M3": 60, "M4": 15, "M5": 5, "M6": 5}
_M3_OFFSET_MIN = 5


def _pf(trades: List[float]) -> Optional[float]:
    """Net profit factor of per-trade net pnls. inf when lossless with
    wins; None when nothing either way."""
    wins = sum(p for p in trades if p > 0)
    losses = sum(p for p in trades if p < 0)
    if losses == 0:
        return float("inf") if wins > 0 else None
    return wins / abs(losses)


def _nearest_rank_pct(values: List[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, int(round(pct / 100.0 * len(ordered))))
    return ordered[min(rank, len(ordered)) - 1]


def _percentile_of(real: Optional[float], values: List[float]) -> Optional[float]:
    if real is None or not values:
        return None
    below = sum(1 for v in values if v < real)
    return 100.0 * below / len(values)


def candidato_passes(real_pf: Optional[float], b1_p99: Optional[float],
                     b2_p95: Optional[float]) -> bool:
    """Strict Emenda 2/3 PF bars, without the n_indep gate.

    Infinity comparisons are deliberately left to Python semantics: when the
    benchmark itself is lossless (p95 = inf), a lossless real book does NOT
    pass — ``inf > inf`` is false. This is exactly the always-short-in-a-
    falling-market control.
    """
    if real_pf is None or b1_p99 is None or b2_p95 is None:
        return False
    return real_pf > 1.0 and real_pf > b1_p99 and real_pf > b2_p95


def valid_entry_slots(model: str, start_ms: int, end_ms: int,
                      cadence_minutes: Optional[int] = None) -> List[int]:
    """UTC grid of valid entry instants in ``[start_ms, end_ms]``.

    Grids are phase-aligned to the Unix epoch, not to the first trade: a
    15-minute slot means minute 00/15/30/45, and M3 means minute :05 of each
    hour. The caller clips the window; this helper only encodes cadence.
    """
    start = int(start_ms)
    end = int(end_ms)
    if end < start:
        return []
    cadence = int(cadence_minutes or _MODEL_CADENCE_MIN.get(model, 5))
    step = max(5, cadence) * MINUTE_MS
    offset = _M3_OFFSET_MIN * MINUTE_MS if model == "M3" else 0
    delta = (start - offset) % step
    first = start if delta == 0 else start + (step - delta)
    out: List[int] = []
    ts = first
    while ts <= end:
        out.append(ts)
        ts += step
    return out


def _exit_reason_counts() -> Dict[str, int]:
    return {"sl": 0, "tp": 0, "time": 0, "unresolved": 0, "no_entry_price": 0}


def m6_replica_hold_ms(trade: Dict[str, Any]) -> int:
    """Maximum replica hold for M6 under the Emenda-5 timing rule.

    An agent-closed real trade bounds replicas to the real duration;
    every other exit kind keeps the fixed 8h maximum hold.
    """
    if str(trade.get("exit_reason") or "") == "agent":
        return max(0, int(trade.get("exit_ts_ms") or 0) - int(trade.get("entry_ts_ms") or 0))
    try:
        hold = int(trade.get("hold_ms") or 0)
    except (TypeError, ValueError):
        hold = 0
    return hold if hold > 0 else int(8 * HOUR_MS)


def _agent_exit_mid(trade: Dict[str, Any]) -> Optional[float]:
    """Observed M6 close quote, before the original side's slippage."""
    try:
        detail = json.loads(trade.get("detail_json") or "{}")
        value = detail.get("execution_mid") if isinstance(detail, dict) else None
        if isinstance(value, bool):
            return None
        mid = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return mid if math.isfinite(mid) and mid > 0 else None


def _trade_exit_params(trade: Dict[str, Any], model: Optional[str] = None) -> Tuple[float, float, int]:
    """(sl_pct, tp_pct, hold_ms) frozen into the real trade at entry.

    The ledger stores absolute SL/TP prices plus the hold. The percentages are
    recovered against the trade's own entry fill and then re-applied to each
    replica's entry fill; missing legacy rows fall back to frozen §3 M1–M4
    constants. M5 rows carry the spec-validated values copied at close.
    """
    side = str(trade.get("side") or "long")
    try:
        entry = float(trade.get("entry_price") or 0.0)
    except (TypeError, ValueError):
        entry = 0.0
    sl_pct = float(STOP_LOSS_PCT)
    tp_pct = float(TAKE_PROFIT_PCT)
    if entry > 0:
        try:
            sl_price = float(trade["sl_price"]) if trade.get("sl_price") is not None else None
            tp_price = float(trade["tp_price"]) if trade.get("tp_price") is not None else None
        except (TypeError, ValueError):
            sl_price = tp_price = None
        if sl_price is not None:
            pct = ((1.0 - sl_price / entry) if side == "long"
                   else (sl_price / entry - 1.0)) * 100.0
            if math.isfinite(pct) and pct > 0:
                sl_pct = pct
        if tp_price is not None:
            pct = ((tp_price / entry - 1.0) if side == "long"
                   else (1.0 - tp_price / entry)) * 100.0
            if math.isfinite(pct) and pct > 0:
                tp_pct = pct
    try:
        hold_ms = int(trade.get("hold_ms") or 0)
    except (TypeError, ValueError):
        hold_ms = 0
    if hold_ms <= 0:
        hold_ms = int((8 if model == "M6" else TIME_EXIT_H) * HOUR_MS)
    if model == "M6":
        hold_ms = m6_replica_hold_ms(trade)
    return sl_pct, tp_pct, hold_ms


def _empty_side() -> Dict[str, Any]:
    return {"p99": None, "p95": None, "percentile_of_real": None,
            "n_replicas": 0, "seed": None, "method": None}


def _fmt_pf(value: Optional[float]) -> str:
    if value is None:
        return "None"
    if value == float("inf"):
        return "inf"
    return f"{value:.3f}"


class RandomBenchmark:
    """Builds and evaluates the B1/B2 replica distributions for one model."""

    def __init__(self, ledger: PaperLedger, bot_db: Path,
                 funding_source: Optional[MemoryFeatureSource] = None,
                 window_start_ms: Optional[int] = None,
                 window_end_ms: Optional[int] = None,
                 m5_db: Optional[Path] = None) -> None:
        self.ledger = ledger
        self.bot_db = Path(bot_db)
        self.funding_source = funding_source or MemoryFeatureSource()
        self.window_start_ms = int(window_start_ms) if window_start_ms is not None else None
        self.window_end_ms = int(window_end_ms) if window_end_ms is not None else None
        self.m5_db = Path(m5_db) if m5_db is not None else None
        self._m5_cadences: Optional[Dict[str, int]] = None

    # -- data access ---------------------------------------------------------

    def _candles_index(self, symbols: List[str], from_ms: int, to_ms: int
                       ) -> Dict[str, Tuple[List[int], List[float], List[float], List[float]]]:
        """symbol -> (sorted minute ts, highs, lows, closes) for exit replay."""
        out: Dict[str, Tuple[List[int], List[float], List[float], List[float]]] = {}
        if not self.bot_db.exists():
            return out
        try:
            con = sqlite3.connect(f"file:{self.bot_db}?mode=ro", uri=True, timeout=5.0)
        except sqlite3.Error:
            return out
        try:
            for sym in symbols:
                try:
                    rows = con.execute(
                        "SELECT timestamp_ms, high, low, close FROM candles_1m"
                        " WHERE symbol=? AND timestamp_ms>=? AND timestamp_ms<=?"
                        " ORDER BY timestamp_ms", (sym, from_ms, to_ms)).fetchall()
                    canon = canonical_candle_rows(rows)
                    out[sym] = ([int(r[0]) for r in canon],
                                [float(r[1]) for r in canon],
                                [float(r[2]) for r in canon],
                                [float(r[3]) for r in canon])
                except sqlite3.Error:
                    out[sym] = ([], [], [], [])
        finally:
            con.close()
        return out

    @staticmethod
    def _minute_close(ts_index: List[int], closes: List[float],
                      ref_ts_ms: int) -> Tuple[Optional[float], int]:
        """Close of the minute just before ``ref_ts_ms``, scanning back up to
        PRICE_LOOKBACK_MIN minutes. Returns (close, minutes_back)."""
        minute = (int(ref_ts_ms) // MINUTE_MS) * MINUTE_MS - MINUTE_MS
        for back in range(PRICE_LOOKBACK_MIN + 1):
            idx = bisect.bisect_right(ts_index, minute) - 1
            if idx >= 0 and ts_index[idx] == minute:
                return closes[idx], back
            minute -= MINUTE_MS
        return None, PRICE_LOOKBACK_MIN + 1

    # Backwards-compatible name used by the original M5 benchmark tests.
    _exit_close = _minute_close

    @staticmethod
    def _scan_candles(series: Tuple[List[int], List[float], List[float], List[float]],
                      entry_ts_ms: int):
        """Closed-minute rows from the entry minute forward for ``scan_exit``.

        The generator is lazy: ``scan_exit`` stops consuming at the SL/TP/hold
        hit, so no post-exit candle is materialized or inspected.
        """
        ts_index, highs, lows, closes = series
        first_minute = (int(entry_ts_ms) // MINUTE_MS) * MINUTE_MS
        start = bisect.bisect_left(ts_index, first_minute)
        return (
            (ts_index[i], highs[i], lows[i], closes[i])
            for i in range(start, len(ts_index))
        )

    @staticmethod
    def _agent_deadline_mid(
        trade: Dict[str, Any],
        series: Tuple[List[int], List[float], List[float], List[float]],
        entry_ts: int, deadline: int, fixed_timing: bool,
    ) -> Optional[float]:
        """Price an M6 agent exit between candle closes without looking ahead."""
        # A recorded quote cannot replace the last eligible stop/target scan.
        minute = (deadline // MINUTE_MS - 1) * MINUTE_MS
        price = None
        if minute >= first_scan_minute(entry_ts):
            times, _, _, closes = series
            i = bisect.bisect_left(times, minute)
            if i >= len(times) or times[i] != minute:
                return None
            price = closes[i]
            if not math.isfinite(price) or price <= 0:
                return None

        if fixed_timing:
            # Only B1 has the same entry and exit instants as the real trade.
            if deadline != int(trade["exit_ts_ms"]) or deadline < entry_ts:
                return None
            return _agent_exit_mid(trade)
        # B2 needs its own post-entry close, even for a sub-minute hold.
        return price

    def _replica_pnl(self, trade: Dict[str, Any], side: str, entry_ts: int,
                     entry_mid: Optional[float],
                     series: Tuple[List[int], List[float], List[float], List[float]],
                     entry_price_fallback: bool = False,
                     model: Optional[str] = None, *, fixed_timing: bool = False
                     ) -> Tuple[Optional[float], Dict[str, Any]]:
        """Replay one replica trade through the ledger's own exit function.

        Entry costs/slippage and funding match the paper accounting. The exit
        price returned by ``scan_exit`` is already slippage-adjusted exactly
        like the live ledger fill.
        """
        diag = {"reason": "no_entry_price",
                "entry_price_fallback": bool(entry_price_fallback),
                "unresolved": False}
        if entry_mid is None or not math.isfinite(float(entry_mid)) or float(entry_mid) <= 0:
            return None, diag
        entry_fill = entry_fill_price(float(entry_mid), side)
        qty = NOTIONAL_USD / entry_fill
        sl_pct, tp_pct, hold_ms = _trade_exit_params(trade, model=model)
        agent_exit = model == "M6" and trade.get("exit_reason") == "agent"
        deadline = int(entry_ts) + hold_ms
        scan_position = {
            "entry_ts_ms": int(entry_ts),
            "side": side,
            "sl_price": stop_price(entry_fill, side, sl_pct),
            "tp_price": take_profit_price(entry_fill, side, tp_pct),
            "hold_ms": hold_ms,
        }
        # A discretionary M6 exit is a hard cutoff. The candle containing
        # that instant can include later highs/lows, even for long holds.
        event, _missing, _max_gap = scan_exit(
            scan_position,
            self._scan_candles(series, int(entry_ts)),
            deadline if agent_exit else deadline + MINUTE_MS,
        )
        if event is not None:
            exit_ts = int(event.ts_ms) + MINUTE_MS
            exit_fill = float(event.price)
            diag["reason"] = event.reason
        else:
            mid = None
            if agent_exit:
                mid = self._agent_deadline_mid(trade, series, entry_ts, deadline, fixed_timing)
            if mid is None:
                # A synthetic flat fill would charge costs on an unknown move.
                diag.update(reason="unresolved", unresolved=True)
                return None, diag
            exit_ts = deadline
            exit_fill = exit_fill_price(mid, side)
            diag["reason"] = "agent" if fixed_timing else "time"
        funding, _n = _funding_usd(self.funding_source, trade["symbol"],
                                   side, int(entry_ts), exit_ts)
        pnl = (gross_pnl(side, qty, entry_fill, exit_fill)
               - fee_usd(NOTIONAL_USD) - fee_usd(qty * exit_fill) - funding)
        return pnl, diag

    def _m5_cadence_map(self) -> Dict[str, int]:
        if self._m5_cadences is not None:
            return self._m5_cadences
        out: Dict[str, int] = {}
        if self.m5_db is not None and self.m5_db.exists():
            try:
                con = sqlite3.connect(f"file:{self.m5_db}?mode=ro", uri=True, timeout=5.0)
                con.row_factory = sqlite3.Row
            except sqlite3.Error:
                con = None
            if con is not None:
                try:
                    rows = con.execute(
                        "SELECT sha256, spec_json FROM lf_m5_specs").fetchall()
                    for row in rows:
                        try:
                            spec = json.loads(row["spec_json"])
                            cadence = int(spec.get("cadence_minutes"))
                        except Exception:
                            continue
                        if cadence >= 5 and cadence % 5 == 0:
                            out[str(row["sha256"])] = cadence
                except sqlite3.Error:
                    pass
                finally:
                    con.close()
        self._m5_cadences = out
        return out

    def _cadence_minutes(self, model: str, trade: Dict[str, Any]) -> int:
        if model != "M5":
            return _MODEL_CADENCE_MIN.get(model, 5)
        sha = str(trade.get("agent_version") or "")
        return self._m5_cadence_map().get(sha, 5)

    # -- replica constructors -------------------------------------------------

    def _b1_replicas(self, model: str, trades: List[Dict[str, Any]],
                     candles: Dict[str, Tuple[List[int], List[float], List[float], List[float]]],
                     seed: int, n_replicas: int) -> Tuple[List[float], Dict[str, Any]]:
        replica_pfs: List[float] = []
        diag = {"n_entry_price_fallback": 0, "n_unresolved_replays": 0,
                "exit_reasons": _exit_reason_counts()}
        if model == "M6":
            diag["exit_reasons"]["agent"] = 0
        for replica_i in range(n_replicas):
            rng = random.Random(seed + replica_i)
            pnls: List[float] = []
            for t in trades:
                side = rng.choice(("long", "short"))
                try:
                    entry_mid: Optional[float] = float(t.get("entry_mid") or 0.0)
                except (TypeError, ValueError):
                    entry_mid = None
                series = candles.get(t["symbol"], ([], [], [], []))
                pnl, d = self._replica_pnl(
                    t, side, int(t["entry_ts_ms"]), entry_mid, series,
                    model=model, fixed_timing=True)
                if d["entry_price_fallback"]:
                    diag["n_entry_price_fallback"] += 1
                if d["unresolved"]:
                    diag["n_unresolved_replays"] += 1
                diag["exit_reasons"][d["reason"]] += 1
                if pnl is not None:
                    pnls.append(pnl)
            pf = _pf(pnls)
            if pf is not None:
                replica_pfs.append(pf)
        return replica_pfs, diag

    def _b2_slot_options(self, model: str, trades: List[Dict[str, Any]],
                         window_start: int, window_end: int
                         ) -> Tuple[List[Tuple[List[int], int]], int]:
        """Precompute per-trade valid entry slots. Each tuple is
        (slot choices, hold_ms). The last valid slot is window_end minus the
        trade's maximum hold — never its realized duration, which may have
        ended early on SL/TP. Fallback to the real entry only when the window
        is degenerate — counted and declared in the output."""
        options: List[Tuple[List[int], int]] = []
        n_fallback = 0
        for t in trades:
            entry = int(t["entry_ts_ms"])
            _sl_pct, _tp_pct, hold_ms = _trade_exit_params(t, model=model)
            latest_start = int(window_end) - hold_ms
            cadence = self._cadence_minutes(model, t)
            slots = valid_entry_slots(model, window_start, latest_start,
                                      cadence_minutes=cadence)
            if not slots:
                slots = [entry]
                n_fallback += 1
            options.append((slots, hold_ms))
        return options, n_fallback

    def _b2_replicas(self, model: str, trades: List[Dict[str, Any]],
                     candles: Dict[str, Tuple[List[int], List[float], List[float], List[float]]],
                     window_start: int, window_end: int,
                     seed: int, n_replicas: int) -> Tuple[List[float], Dict[str, Any]]:
        slot_options, n_slot_fallback = self._b2_slot_options(
            model, trades, window_start, window_end)
        replica_pfs: List[float] = []
        diag = {"n_entry_price_fallback": 0, "n_unresolved_replays": 0,
                "n_slot_fallback": n_slot_fallback,
                "exit_reasons": _exit_reason_counts()}
        for replica_i in range(n_replicas):
            rng = random.Random(seed + replica_i)
            pnls: List[float] = []
            for t, (slots, _hold_ms) in zip(trades, slot_options):
                side = str(t["side"])
                entry_ts = rng.choice(slots)
                series = candles.get(t["symbol"], ([], [], [], []))
                ts_index, _highs, _lows, closes = series
                entry_close, _ = self._minute_close(ts_index, closes, entry_ts)
                if entry_close is not None and entry_close <= 0:
                    entry_close = None
                entry_mid = entry_close
                pnl, d = self._replica_pnl(
                    t, side, entry_ts, entry_mid, series,
                    entry_price_fallback=False, model=model)
                if d["entry_price_fallback"]:
                    diag["n_entry_price_fallback"] += 1
                if d["unresolved"]:
                    diag["n_unresolved_replays"] += 1
                diag["exit_reasons"][d["reason"]] += 1
                if pnl is not None:
                    pnls.append(pnl)
            pf = _pf(pnls)
            if pf is not None:
                replica_pfs.append(pf)
        return replica_pfs, diag

    # -- the benchmark ---------------------------------------------------------

    def run(self, model: str = "M5", n_replicas: int = N_REPLICAS) -> Dict[str, Any]:
        trades = self.ledger.closed_trades(model)
        n_indep = self.ledger.n_indep(model)
        real_pnls = [float(t["pnl_net_usd"]) for t in trades]
        real_pf = _pf(real_pnls)
        if not trades:
            return {"model": model, "n_trades": 0, "n_indep": n_indep,
                    "verdict": "INCONCLUSIVO", "cause": "no_trades",
                    "real_pf": None, "p99": None, "p95": None,
                    "percentile_of_real": None, "n_replicas": 0,
                    "b1": _empty_side(), "b2": _empty_side()}

        real_start = min(int(t["entry_ts_ms"]) for t in trades)
        real_end = max(int(t["exit_ts_ms"]) for t in trades)
        window_start = self.window_start_ms if self.window_start_ms is not None else real_start
        window_end = self.window_end_ms if self.window_end_ms is not None else real_end
        if window_end < window_start:
            window_start, window_end = real_start, real_end
        b2_window_start = max(window_start, real_start)

        max_replay_end = max(
            int(t["entry_ts_ms"]) + _trade_exit_params(t)[2]
            for t in trades
        )
        from_ms = min(real_start, window_start) - MINUTE_MS
        to_ms = max(real_end, window_end, max_replay_end) + MINUTE_MS
        symbols = sorted({t["symbol"] for t in trades})
        candles = self._candles_index(symbols, from_ms - 10 * MINUTE_MS, to_ms)

        seed_material = json.dumps({
            "model": model,
            "window": [b2_window_start, window_end],
            "trades": [(t["symbol"], t["side"], t["entry_ts_ms"], t["exit_ts_ms"])
                       for t in trades],
        }, separators=(",", ":"))
        seed_base = int(hashlib.sha256(seed_material.encode()).hexdigest()[:16], 16)
        seed_b1 = int(hashlib.sha256((seed_material + ":B1").encode()).hexdigest()[:16], 16)
        seed_b2 = int(hashlib.sha256((seed_material + ":B2").encode()).hexdigest()[:16], 16)

        b1_pfs, b1_diag = self._b1_replicas(model, trades, candles, seed_b1, n_replicas)
        b2_pfs, b2_diag = self._b2_replicas(
            model, trades, candles, b2_window_start, window_end, seed_b2, n_replicas)

        # Owner directive 2026-12-27: evidence records the unresolved count
        # AND its share of all requested replays (replicas x trades) per
        # control; the verdict blocks only above MAX_UNRESOLVED_REPLAY_FRACTION.
        n_replays_requested = max(0, int(n_replicas)) * len(trades)

        def unresolved_pct(count: int) -> float:
            if n_replays_requested <= 0:
                return 0.0
            return 100.0 * count / n_replays_requested

        b1 = {
            "p99": _nearest_rank_pct(b1_pfs, 99),
            "p95": _nearest_rank_pct(b1_pfs, 95),
            "percentile_of_real": _percentile_of(real_pf, b1_pfs),
            "n_replicas": len(b1_pfs), "seed": seed_b1,
            "n_exit_price_fallback": b1_diag["n_entry_price_fallback"],
            "n_unresolved_replays": b1_diag["n_unresolved_replays"],
            "unresolved_replay_pct": unresolved_pct(b1_diag["n_unresolved_replays"]),
            "exit_reasons": b1_diag["exit_reasons"],
            "method": "B1 — same trades/symbols/entry mids/entry instants;"
                      " random direction per trade; SL/TP/hold replayed from"
                      " the replica entry through the paper ledger scan_exit"
                      " (SL wins same-minute ties); frozen §3 costs + real"
                      " funding recomputed per replica",
        }
        if model == "M6":
            b1["method"] += ("; agent exits between candle closes use the recorded"
                             " execution mid at the actual exit time")
        b2 = {
            "p99": _nearest_rank_pct(b2_pfs, 99),
            "p95": _nearest_rank_pct(b2_pfs, 95),
            "percentile_of_real": _percentile_of(real_pf, b2_pfs),
            "n_replicas": len(b2_pfs), "seed": seed_b2,
            "n_entry_price_fallback": b2_diag["n_entry_price_fallback"],
            "n_unresolved_replays": b2_diag["n_unresolved_replays"],
            "unresolved_replay_pct": unresolved_pct(b2_diag["n_unresolved_replays"]),
            "n_slot_fallback": b2_diag["n_slot_fallback"],
            "exit_reasons": b2_diag["exit_reasons"],
            "window_start_ms": b2_window_start, "window_end_ms": window_end,
            "method": "B2 — random entry instants on the model cadence grid,"
                      " uniform over instants whose full maximum hold fits"
                      " inside the experiment window (last slot = window_end"
                      " − hold), with the window opening at the model's first"
                      " valid trade; per-trade symbol and side preserved (same"
                      " long/short mixture); entries without a valid candle"
                      " close are excluded as no_entry_price, never priced"
                      " from another trade; SL/TP/hold replayed from the"
                      " replica entry through the paper ledger scan_exit"
                      " (SL wins same-minute ties); frozen §3 costs + real"
                      " funding recomputed per replica",
        }

        if model == "M6":
            b2["method"] += ("; agent exits between candle closes require the last"
                             " fully closed minute within the replica hold")

        # -- Emenda 2/3 verdict tree ------------------------------------------
        if n_indep < MIN_N_INDEP:
            verdict = "INCONCLUSIVO"
            cause = f"n_indep {n_indep} < {MIN_N_INDEP}"
        else:
            # Evidence failures are retryable. Never persist them as a
            # statistical verdict. F-08 still excludes unpriced B2 entries
            # within a replica, and every requested replica must yield a PF.
            # Owner directive 2026-12-27: an unpriced exit is excluded from
            # its replica (never invented PnL) and counted; the verdict
            # blocks only when a control's unresolved share of all requested
            # replays EXCEEDS MAX_UNRESOLVED_REPLAY_FRACTION — exactly at it
            # the verdict proceeds. B1 additionally still blocks on any
            # no_entry_price.
            for name, side in (("B1", b1), ("B2", b2)):
                unresolved_fraction = (
                    side["n_unresolved_replays"] / n_replays_requested
                    if n_replays_requested > 0 else 0.0)
                if (n_replicas <= 0 or side["n_replicas"] != n_replicas
                        or unresolved_fraction > MAX_UNRESOLVED_REPLAY_FRACTION
                        or (name == "B1" and side["exit_reasons"]["no_entry_price"])):
                    raise ValueError(
                        f"{model} {name} incomplete replay: "
                        f"{side['n_replicas']}/{n_replicas} PFs, "
                        f"unresolved={side['n_unresolved_replays']}/{n_replays_requested}"
                        f" ({unresolved_fraction * 100.0:.2f}% of replays,"
                        f" block above {MAX_UNRESOLVED_REPLAY_FRACTION * 100.0:.0f}%), "
                        f"exit counts={side['exit_reasons']}")
            beats = candidato_passes(real_pf, b1["p99"], b2["p95"])
            verdict = "CANDIDATO" if beats else "FAIL"
            cause = (f"real_pf {_fmt_pf(real_pf)} vs B1 p99 {_fmt_pf(b1['p99'])};"
                     f" B2 p95 {_fmt_pf(b2['p95'])}")

        return {
            "model": model, "n_trades": len(trades), "n_indep": n_indep,
            "verdict": verdict, "cause": cause,
            "real_pf": real_pf,
            # legacy flat B1 fields — consumers added before the B1/B2 split
            "p99": b1["p99"], "p95": b1["p95"],
            "percentile_of_real": b1["percentile_of_real"],
            "n_replicas": b1["n_replicas"],
            "n_exit_price_fallback": b1["n_exit_price_fallback"],
            "n_unresolved_replays": b1["n_unresolved_replays"],
            "unresolved_replay_pct": b1["unresolved_replay_pct"],
            "seed": seed_base,
            "method": b1["method"],
            "b1": b1, "b2": b2,
        }


# ---------------------------------------------------------------------------
# Loading/running helpers — shared by daemons, CLI and cards
# ---------------------------------------------------------------------------

def experiment_window_bounds_ms(path: Path = EXPERIMENT_START_PATH
                                ) -> Tuple[Optional[int], Optional[int]]:
    """(start_ms, end_ms) from experiment_start.json; either may be None.
    ``start_date`` accepts the same strict bare-date/ISO-UTC forms as
    ``window_end`` — no timezone guessing."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None, None
    if not isinstance(raw, dict):
        return None, None
    return (parse_window_end_ms(raw.get("start_date")),
            experiment_window_end_ms(path))


def load_funding_source(recorder_db: Path,
                        coins: Tuple[str, ...] = COINS) -> MemoryFeatureSource:
    """Read carry rows into the in-memory feature source used by funding
    accrual. Missing/corrupt fragments degrade to zero funding rows — never
    invented rates."""
    source = MemoryFeatureSource()
    rec_path = Path(recorder_db)
    if not rec_path.exists():
        return source
    try:
        con = sqlite3.connect(f"file:{rec_path}?mode=ro", uri=True, timeout=5.0)
        con.row_factory = sqlite3.Row
    except sqlite3.Error:
        return source
    try:
        for coin in coins:
            series: List[Tuple[int, int, Dict[str, Any]]] = []
            try:
                rows = con.execute(
                    "SELECT ts_fetch_ms, as_of, agent_json FROM carry_cycles"
                    " WHERE coin=? AND ok=1 AND agent_json IS NOT NULL"
                    " ORDER BY ts_fetch_ms", (coin,)).fetchall()
            except sqlite3.Error:
                rows = []
            for r in rows:
                as_of_ms = _parse_iso_ms(r["as_of"])
                if as_of_ms is None:
                    continue
                try:
                    frag = json.loads(r["agent_json"])
                except Exception:
                    continue
                if isinstance(frag, dict):
                    series.append((int(r["ts_fetch_ms"]), as_of_ms, frag))
            source.carry_rows[coin] = series
    finally:
        con.close()
    return source


def run_model_benchmark(ledger: PaperLedger, recorder_db: Path, bot_db: Path,
                        model: str, *,
                        start_path: Path = EXPERIMENT_START_PATH,
                        m5_db: Optional[Path] = None,
                        n_replicas: int = N_REPLICAS,
                        funding_source: Optional[MemoryFeatureSource] = None
                        ) -> Dict[str, Any]:
    """Compute one model's B1/B2 benchmark with the experiment window applied."""
    window_start, window_end = experiment_window_bounds_ms(start_path)
    source = funding_source or load_funding_source(recorder_db)
    bench = RandomBenchmark(
        ledger, bot_db, funding_source=source,
        window_start_ms=window_start, window_end_ms=window_end,
        m5_db=m5_db)
    return bench.run(model, n_replicas=n_replicas)


def run_and_persist_benchmarks(ledger: PaperLedger, recorder_db: Path, bot_db: Path,
                               *, models: Tuple[str, ...] = ("M1", "M2", "M3", "M4", "M5", "M6"),
                               start_path: Path = EXPERIMENT_START_PATH,
                               m5_db: Optional[Path] = None,
                               n_replicas: int = N_REPLICAS,
                               ts_ms: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
    """Compute + append benchmark evidence rows for models. Returns model ->
    result. The ledger table is append-only evidence; cards read the newest."""
    now = int(ts_ms) if ts_ms is not None else int(time.time() * 1000)
    source = load_funding_source(recorder_db)
    out: Dict[str, Dict[str, Any]] = {}
    for model in models:
        result = run_model_benchmark(
            ledger, recorder_db, bot_db, model,
            start_path=start_path, m5_db=m5_db, n_replicas=n_replicas,
            funding_source=source)
        ledger.record_benchmark(model, now, result)
        out[model] = result
    return out
