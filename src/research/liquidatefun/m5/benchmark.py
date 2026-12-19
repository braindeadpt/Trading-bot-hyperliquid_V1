"""M5 random benchmark + Emenda 2 verdict — the statistical control.

Emenda 2 (merged PR #29, 2026-12-19): verdict per model is
- CANDIDATO  ⇔ net PF strictly above the p99 of 1000 random-direction
  replicas AND n_indep >= 30 AND PF > 1;
- FAIL       ⇔ n_indep >= 30 and the CANDIDATO conditions do not hold;
- INCONCLUSIVO ⇔ n_indep < 30.

Replica construction (frozen reading of "mesmo nº de trades e durações"):
each replica copies the REAL trades one-for-one — same symbol, same entry
timestamp, same entry mid, same exit timestamp — but flips a fair coin for
the direction. Costs are the frozen §3 costs recomputed for that direction
(entry/exit taker fees on executed notional, slippage against the
position) plus real funding for the random side over the same hold. The
exit price is the close of the candle minute the real exit scan filled in
(``exit_ts - 60 s``), ± slippage for the replica side — i.e. the replica
exits at the market price of the same minute, never at the real trade's
SL/TP level. Missing exit candle: scan back up to 5 minutes; failing
that, exit at the entry fill (zero move — costs still apply, the
conservative direction).

What this isolates: everything except directional skill is held constant —
timing, frequency, duration, costs, funding environment. A spec whose edge
is real directional selection clears p99; noise does not (1% of the time).

Deterministic: the replica RNG is seeded from the hash of the trade set,
so the same book always yields the same distribution — auditable, no
re-rolling until a number pleases.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import logging
import random
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..paper import PaperLedger, entry_fill_price, exit_fill_price, fee_usd, gross_pnl
from ..models import NOTIONAL_USD
from .backtest import _funding_usd
from .features import MemoryFeatureSource

logger = logging.getLogger(__name__)

MINUTE_MS = 60_000
N_REPLICAS = 1000
EXIT_CANDLE_LOOKBACK_MIN = 5
MIN_N_INDEP = 30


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


class RandomBenchmark:
    """Builds and evaluates the replica distribution for one model."""

    def __init__(self, ledger: PaperLedger, bot_db: Path,
                 funding_source: Optional[MemoryFeatureSource] = None) -> None:
        self.ledger = ledger
        self.bot_db = Path(bot_db)
        self.funding_source = funding_source or MemoryFeatureSource()

    # -- data access ---------------------------------------------------------

    def _candles_index(self, symbols: List[str], from_ms: int, to_ms: int
                       ) -> Dict[str, Tuple[List[int], List[float]]]:
        """symbol -> (sorted minute ts, closes) covering the trade window."""
        out: Dict[str, Tuple[List[int], List[float]]] = {}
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
                        "SELECT timestamp_ms, close FROM candles_1m"
                        " WHERE symbol=? AND timestamp_ms>=? AND timestamp_ms<=?"
                        " ORDER BY timestamp_ms", (sym, from_ms, to_ms)).fetchall()
                    out[sym] = ([int(r[0]) for r in rows],
                                [float(r[1]) for r in rows])
                except sqlite3.Error:
                    out[sym] = ([], [])
        finally:
            con.close()
        return out

    @staticmethod
    def _exit_close(ts_index: List[int], closes: List[float],
                    exit_ts_ms: int) -> Tuple[Optional[float], int]:
        """Close of the candle minute the exit filled in, scanning back up
        to EXIT_CANDLE_LOOKBACK_MIN minutes. Returns (close, minutes_back)."""
        minute = (exit_ts_ms // MINUTE_MS) * MINUTE_MS - MINUTE_MS
        for back in range(EXIT_CANDLE_LOOKBACK_MIN + 1):
            idx = bisect.bisect_right(ts_index, minute) - 1
            if idx >= 0 and ts_index[idx] == minute:
                return closes[idx], back
            minute -= MINUTE_MS
        return None, EXIT_CANDLE_LOOKBACK_MIN + 1

    # -- the benchmark ------------------------------------------------------------

    def run(self, model: str = "M5", n_replicas: int = N_REPLICAS) -> Dict[str, Any]:
        trades = self.ledger.closed_trades(model)
        n_indep = self.ledger.n_indep(model)
        real_pnls = [float(t["pnl_net_usd"]) for t in trades]
        real_pf = _pf(real_pnls)
        if not trades:
            return {"model": model, "n_trades": 0, "n_indep": n_indep,
                    "verdict": "INCONCLUSIVO", "cause": "no_trades",
                    "real_pf": None, "p99": None, "n_replicas": 0}
        from_ms = min(int(t["entry_ts_ms"]) for t in trades) - MINUTE_MS
        to_ms = max(int(t["exit_ts_ms"]) for t in trades) + MINUTE_MS
        symbols = sorted({t["symbol"] for t in trades})
        candles = self._candles_index(symbols, from_ms - 10 * MINUTE_MS, to_ms)

        # deterministic seed from the exact trade set — same book, same replicas
        seed_material = json.dumps(
            [(t["symbol"], t["entry_ts_ms"], t["exit_ts_ms"]) for t in trades],
            separators=(",", ":"))
        seed = int(hashlib.sha256(seed_material.encode()).hexdigest()[:16], 16)

        replica_pfs: List[float] = []
        n_price_fallback = 0
        for replica_i in range(n_replicas):
            rng = random.Random(seed + replica_i)
            pnls: List[float] = []
            for t in trades:
                side = rng.choice(("long", "short"))
                entry_mid = float(t["entry_mid"])
                if entry_mid <= 0:
                    continue
                entry_fill = entry_fill_price(entry_mid, side)
                qty = NOTIONAL_USD / entry_fill
                ts_index, closes = candles.get(t["symbol"], ([], []))
                close, _back = self._exit_close(ts_index, closes,
                                                int(t["exit_ts_ms"]))
                if close is None or close <= 0:
                    close = entry_fill  # conservative zero-move fallback
                    n_price_fallback += 1
                exit_fill = exit_fill_price(close, side)
                funding, _n = _funding_usd(self.funding_source, t["symbol"],
                                           side, int(t["entry_ts_ms"]),
                                           int(t["exit_ts_ms"]))
                pnl = (gross_pnl(side, qty, entry_fill, exit_fill)
                       - fee_usd(NOTIONAL_USD) - fee_usd(qty * exit_fill) - funding)
                pnls.append(pnl)
            pf = _pf(pnls)
            if pf is not None:
                replica_pfs.append(pf)
        p99 = _nearest_rank_pct(replica_pfs, 99)
        p95 = _nearest_rank_pct(replica_pfs, 95)

        # -- Emenda 2 verdict tree ------------------------------------------------
        if n_indep < MIN_N_INDEP:
            verdict = "INCONCLUSIVO"
            cause = f"n_indep {n_indep} < {MIN_N_INDEP}"
        else:
            beats = (real_pf is not None and p99 is not None
                     and real_pf > p99 and real_pf > 1.0)
            verdict = "CANDIDATO" if beats else "FAIL"
            cause = (f"real_pf {real_pf:.3f} vs p99 {p99:.3f}" if real_pf is not None
                     and p99 is not None else "pf_undefined")
        percentile_of_real = None
        if real_pf is not None and replica_pfs:
            below = sum(1 for v in replica_pfs if v < real_pf)
            percentile_of_real = 100.0 * below / len(replica_pfs)
        return {
            "model": model, "n_trades": len(trades), "n_indep": n_indep,
            "verdict": verdict, "cause": cause,
            "real_pf": real_pf, "p99": p99, "p95": p95,
            "n_replicas": len(replica_pfs),
            "percentile_of_real": percentile_of_real,
            "n_exit_price_fallback": n_price_fallback,
            "seed": seed,
            "method": "same trades/symbols/entry mids/exit times; random"
                      " direction per trade; exit at the market close of the"
                      " real exit minute; frozen §3 costs + real funding"
                      " recomputed per replica",
        }
