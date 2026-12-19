"""Liquidate.Fun random benchmarks B1/B2 + Emenda 2/3 verdicts.

B1 (direction control): each replica copies the real trades one-for-one —
same symbol, entry timestamp, entry mid and duration — but flips a fair coin
for the direction. It isolates directional selection.

B2 (timing control): each replica keeps every trade's symbol, side and
duration, but draws the entry instant at random inside the experiment window
on the model's valid cadence grid. The long/short mixture is therefore exactly
the real book's mixture; what changes is WHEN those same trades are taken.
Entry/exit prices are market closes of the relevant closed minute, with the
same slippage, taker fees and real funding as the paper ledger. Durations are
preserved one-for-one, so the replica never inherits the real trade's SL/TP
level — the same conservative reading already frozen for B1.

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
import random
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    COINS,
    EXPERIMENT_START_PATH,
    NOTIONAL_USD,
    experiment_window_end_ms,
    parse_window_end_ms,
)
from .paper import PaperLedger, entry_fill_price, exit_fill_price, fee_usd, gross_pnl
from .m5.backtest import _funding_usd
from .m5.features import MemoryFeatureSource, _parse_iso_ms

logger = logging.getLogger(__name__)

MINUTE_MS = 60_000
HOUR_MS = 3_600_000
N_REPLICAS = 1000
PRICE_LOOKBACK_MIN = 5
MIN_N_INDEP = 30

# Valid entry grids. M3 evaluates only at the first 5-minute cycle after the
# UTC hour; M4 is a 15-minute agent slot; M1/M2 use the base 5-minute grid.
# M5 specs carry their own cadence (multiple of 5); 5 is the conservative
# fallback when an old trade's spec hash is unavailable.
_MODEL_CADENCE_MIN = {"M1": 5, "M2": 5, "M3": 60, "M4": 15, "M5": 5}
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
                       ) -> Dict[str, Tuple[List[int], List[float]]]:
        """symbol -> (sorted minute ts, closes) covering the benchmark window."""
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

    def _b1_replicas(self, trades: List[Dict[str, Any]],
                     candles: Dict[str, Tuple[List[int], List[float]]],
                     seed: int, n_replicas: int) -> Tuple[List[float], int]:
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
                close, _back = self._minute_close(ts_index, closes,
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
        return replica_pfs, n_price_fallback

    def _b2_slot_options(self, model: str, trades: List[Dict[str, Any]],
                         window_start: int, window_end: int
                         ) -> Tuple[List[Tuple[List[int], int]], int]:
        """Precompute per-trade valid entry slots. Each tuple is
        (slot choices, duration_ms). Fallback to the real entry only when the
        window is degenerate — counted and declared in the output."""
        options: List[Tuple[List[int], int]] = []
        n_fallback = 0
        for t in trades:
            entry = int(t["entry_ts_ms"])
            duration = max(MINUTE_MS, int(t["exit_ts_ms"]) - entry)
            latest_start = int(window_end) - duration
            cadence = self._cadence_minutes(model, t)
            slots = valid_entry_slots(model, window_start, latest_start,
                                      cadence_minutes=cadence)
            if not slots:
                slots = [entry]
                n_fallback += 1
            options.append((slots, duration))
        return options, n_fallback

    def _b2_replicas(self, model: str, trades: List[Dict[str, Any]],
                     candles: Dict[str, Tuple[List[int], List[float]]],
                     window_start: int, window_end: int,
                     seed: int, n_replicas: int) -> Tuple[List[float], Dict[str, int]]:
        slot_options, n_slot_fallback = self._b2_slot_options(
            model, trades, window_start, window_end)
        replica_pfs: List[float] = []
        n_price_fallback = 0
        for replica_i in range(n_replicas):
            rng = random.Random(seed + replica_i)
            pnls: List[float] = []
            for t, (slots, duration) in zip(trades, slot_options):
                side = str(t["side"])
                entry_ts = rng.choice(slots)
                exit_ts = entry_ts + duration
                ts_index, closes = candles.get(t["symbol"], ([], []))
                entry_close, _ = self._minute_close(ts_index, closes, entry_ts)
                exit_close, _ = self._minute_close(ts_index, closes, exit_ts)
                if entry_close is not None and entry_close <= 0:
                    entry_close = None
                if exit_close is not None and exit_close <= 0:
                    exit_close = None
                if entry_close is None and exit_close is None:
                    # Degenerate data hole: keep the trade but make it a
                    # cost-only zero-move using the real entry scale — never
                    # invented profit either way.
                    base = float(t["entry_mid"] or 0.0)
                    if base <= 0:
                        continue
                    entry_close = exit_close = base
                    n_price_fallback += 1
                elif entry_close is None:
                    entry_close = exit_close
                    n_price_fallback += 1
                elif exit_close is None:
                    exit_close = entry_close
                    n_price_fallback += 1
                assert entry_close is not None and exit_close is not None
                entry_fill = entry_fill_price(entry_close, side)
                qty = NOTIONAL_USD / entry_fill
                exit_fill = exit_fill_price(exit_close, side)
                funding, _n = _funding_usd(self.funding_source, t["symbol"],
                                           side, entry_ts, exit_ts)
                pnl = (gross_pnl(side, qty, entry_fill, exit_fill)
                       - fee_usd(NOTIONAL_USD) - fee_usd(qty * exit_fill) - funding)
                pnls.append(pnl)
            pf = _pf(pnls)
            if pf is not None:
                replica_pfs.append(pf)
        return replica_pfs, {"n_entry_price_fallback": n_price_fallback,
                             "n_slot_fallback": n_slot_fallback}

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

        from_ms = min(real_start, window_start) - MINUTE_MS
        to_ms = max(real_end, window_end) + MINUTE_MS
        symbols = sorted({t["symbol"] for t in trades})
        candles = self._candles_index(symbols, from_ms - 10 * MINUTE_MS, to_ms)

        seed_material = json.dumps({
            "model": model,
            "window": [window_start, window_end],
            "trades": [(t["symbol"], t["side"], t["entry_ts_ms"], t["exit_ts_ms"])
                       for t in trades],
        }, separators=(",", ":"))
        seed_base = int(hashlib.sha256(seed_material.encode()).hexdigest()[:16], 16)
        seed_b1 = int(hashlib.sha256((seed_material + ":B1").encode()).hexdigest()[:16], 16)
        seed_b2 = int(hashlib.sha256((seed_material + ":B2").encode()).hexdigest()[:16], 16)

        b1_pfs, b1_fallbacks = self._b1_replicas(trades, candles, seed_b1, n_replicas)
        b2_pfs, b2_diag = self._b2_replicas(
            model, trades, candles, window_start, window_end, seed_b2, n_replicas)

        b1 = {
            "p99": _nearest_rank_pct(b1_pfs, 99),
            "p95": _nearest_rank_pct(b1_pfs, 95),
            "percentile_of_real": _percentile_of(real_pf, b1_pfs),
            "n_replicas": len(b1_pfs), "seed": seed_b1,
            "n_exit_price_fallback": b1_fallbacks,
            "method": "B1 — same trades/symbols/entry mids/entry instants/"
                      "durations; random direction per trade; exit at the"
                      " market close of the real exit minute; frozen §3"
                      " costs + real funding recomputed per replica",
        }
        b2 = {
            "p99": _nearest_rank_pct(b2_pfs, 99),
            "p95": _nearest_rank_pct(b2_pfs, 95),
            "percentile_of_real": _percentile_of(real_pf, b2_pfs),
            "n_replicas": len(b2_pfs), "seed": seed_b2,
            "n_entry_price_fallback": b2_diag["n_entry_price_fallback"],
            "n_slot_fallback": b2_diag["n_slot_fallback"],
            "window_start_ms": window_start, "window_end_ms": window_end,
            "method": "B2 — random entry instants on the model cadence grid,"
                      " uniform over the experiment-window instants whose"
                      " full preserved duration still fits inside the window;"
                      " per-trade symbol, side and duration preserved (same"
                      " long/short mixture); entry/exit at market closes of"
                      " closed minutes; frozen §3 costs + real funding"
                      " recomputed per replica",
        }

        # -- Emenda 2/3 verdict tree ------------------------------------------
        if n_indep < MIN_N_INDEP:
            verdict = "INCONCLUSIVO"
            cause = f"n_indep {n_indep} < {MIN_N_INDEP}"
        else:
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
                               *, models: Tuple[str, ...] = ("M1", "M2", "M3", "M4", "M5"),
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
