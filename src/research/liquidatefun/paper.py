"""Liquidate.Fun paper ledger — frozen prereg §3/§4, zero real orders.

Own SQLite ``data/liquidatefun/paper.db``: ``lf_positions``, ``lf_trades``,
``lf_nav``, ``lf_decisions`` (+ ``lf_model_state``) all keyed by ``model``.

Execution simulation contract (prereg §3), pinned here exactly once:
- 10 000 USD per model; 1 000 USD notional per trade; one open position per
  model/symbol; no pyramiding.
- Entry price = recorded HL mid adjusted by 0,020% slippage AGAINST the
  position (long pays more, short receives less). Taker 0,045%/side.
- SL 1,0% / TP 1,5% / time exit 4h, evaluated with the bot's OWN recorded
  HL 1m candles (bot.db, read-only): long SL when low <= stop, TP when
  high >= tp; short mirrored; SL+TP inside the same minute counts SL
  (frozen conservative rule); fills at the level ± slippage; time exit at
  the close of the minute completing 4h ± slippage.
- Missing 1m candle: recorded and evaluation continues at the next
  available minute — a gap never ends the scan (never skips a SL).
- Entry timestamps are the aligned 5-min cycle boundary, so the entry
  minute candle is entirely post-entry — no pre-entry price contamination.
- Funding: HL hourly real rate from carry rows (``hl_rate_8h_pct / 8`` —
  linear normalization, HL is natively 1h; verified against probe values),
  applied at each UTC hour boundary crossed with the position open
  (``entry_ts < H <= exit_ts``); long pays positive funding. The rule is
  recorded per trade in detail_json for the amendment report.
- Kill (§4): n_indep >= 100 and net PF <= 1,0; or net DD <= -25% of the
  10k allocation. On kill: close positions at the next valid mid, state
  ``closed``. Key expiry → stop, state INCONCLUSIVO, never PASS/FAIL.

The module never reads recorder.db/bot.db itself — the daemon assembles
inputs. Everything here is pure-or-db, time injectable.
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .models import (
    CAPITAL_PER_MODEL_USD,
    KILL_DD_FRAC,
    KILL_N_INDEP,
    KILL_PF_NET,
    NOTIONAL_USD,
    SLIPPAGE_PCT,
    STOP_LOSS_PCT,
    TAKER_FEE_PCT,
    TAKE_PROFIT_PCT,
    TIME_EXIT_H,
)

logger = logging.getLogger(__name__)

DEFAULT_PAPER_DB = Path("data/liquidatefun/paper.db")
MINUTE_MS = 60_000
HOUR_MS = 3_600_000
MATURITY_MS = 90 * 24 * HOUR_MS     # §4: 90-day experiment clock
MIN_N_INDEP_CONCLUSIVE = 30         # §4: below this the verdict is INCONCLUSIVO
# a candle hole is the count of consecutive missing 1m minutes; strictly
# more than 5 missing minutes flags the trade (6+ consecutive missing 1m bars)
DATA_GAP_FLAG_MINUTES = 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lf_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty REAL NOT NULL,
    notional_usd REAL NOT NULL,
    entry_ts_ms INTEGER NOT NULL,
    entry_mid REAL NOT NULL,
    entry_price REAL NOT NULL,
    sl_price REAL NOT NULL,
    tp_price REAL NOT NULL,
    entry_fee_usd REAL NOT NULL,
    funding_usd REAL NOT NULL DEFAULT 0.0,
    funding_events_json TEXT NOT NULL DEFAULT '[]',
    last_eval_ts_ms INTEGER,
    missing_candles INTEGER NOT NULL DEFAULT 0,
    max_gap_min INTEGER NOT NULL DEFAULT 0,
    agent_version TEXT,
    status TEXT NOT NULL DEFAULT 'open'
);
CREATE INDEX IF NOT EXISTS idx_lf_pos_open ON lf_positions(model, symbol, status);
CREATE TABLE IF NOT EXISTS lf_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id INTEGER NOT NULL,
    model TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty REAL NOT NULL,
    notional_usd REAL NOT NULL,
    entry_ts_ms INTEGER NOT NULL,
    entry_mid REAL NOT NULL,
    entry_price REAL NOT NULL,
    sl_price REAL,
    tp_price REAL,
    hold_ms INTEGER,
    exit_ts_ms INTEGER NOT NULL,
    exit_price REAL NOT NULL,
    exit_reason TEXT NOT NULL,
    entry_fee_usd REAL NOT NULL,
    exit_fee_usd REAL NOT NULL,
    funding_usd REAL NOT NULL,
    pnl_gross_usd REAL NOT NULL,
    pnl_net_usd REAL NOT NULL,
    missing_candles INTEGER NOT NULL DEFAULT 0,
    data_gap INTEGER NOT NULL DEFAULT 0,
    data_gap_min INTEGER NOT NULL DEFAULT 0,
    dry INTEGER NOT NULL DEFAULT 0,
    agent_version TEXT,
    detail_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_lf_trades_model ON lf_trades(model, symbol, entry_ts_ms);
CREATE TABLE IF NOT EXISTS lf_nav (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    model TEXT NOT NULL,
    nav REAL NOT NULL,
    realized REAL NOT NULL,
    unrealized REAL NOT NULL,
    n_closed INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lf_nav ON lf_nav(model, ts_ms);
CREATE TABLE IF NOT EXISTS lf_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    model TEXT NOT NULL,
    symbol TEXT NOT NULL,
    decision TEXT NOT NULL,
    signal REAL,
    theta REAL,
    dry INTEGER NOT NULL DEFAULT 0,
    cause TEXT,
    agent_version TEXT,
    detail_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_lf_decisions ON lf_decisions(model, symbol, ts_ms);
CREATE TABLE IF NOT EXISTS lf_model_state (
    model TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    cause TEXT,
    since_ms INTEGER NOT NULL,
    nav_peak REAL NOT NULL,
    first_trade_ts_ms INTEGER,
    verdict TEXT
);
CREATE TABLE IF NOT EXISTS lf_benchmarks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    model TEXT NOT NULL,
    verdict TEXT,
    cause TEXT,
    real_pf REAL,
    n_indep INTEGER,
    n_replicas INTEGER,
    p99 REAL,
    p95 REAL,
    percentile_of_real REAL,
    result_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lf_benchmarks ON lf_benchmarks(model, ts_ms);
"""


# ---------------------------------------------------------------------------
# Pure price math — slippage always AGAINST the position
# ---------------------------------------------------------------------------

def entry_fill_price(mid: float, side: str) -> float:
    """Long buys worse (higher), short sells worse (lower)."""
    slip = SLIPPAGE_PCT / 100.0
    return mid * (1.0 + slip) if side == "long" else mid * (1.0 - slip)


def exit_fill_price(level: float, side: str) -> float:
    """Closing a long sells worse (lower); closing a short buys worse
    (higher) — slippage against the position on every exit kind."""
    slip = SLIPPAGE_PCT / 100.0
    return level * (1.0 - slip) if side == "long" else level * (1.0 + slip)


def stop_price(entry_price: float, side: str,
               sl_pct: float = STOP_LOSS_PCT) -> float:
    sl = sl_pct / 100.0
    return entry_price * (1.0 - sl) if side == "long" else entry_price * (1.0 + sl)


def take_profit_price(entry_price: float, side: str,
                      tp_pct: float = TAKE_PROFIT_PCT) -> float:
    tp = tp_pct / 100.0
    return entry_price * (1.0 + tp) if side == "long" else entry_price * (1.0 - tp)


def fee_usd(notional: float) -> float:
    return notional * TAKER_FEE_PCT / 100.0


def gross_pnl(side: str, qty: float, entry_price: float, exit_price: float) -> float:
    diff = exit_price - entry_price if side == "long" else entry_price - exit_price
    return qty * diff



def _strict_json_nonfinite(value: Any) -> Any:
    """Represent non-finite floats explicitly before writing JSON evidence.

    PF = +inf is meaningful (lossless book), but RFC JSON has no Infinity
    literal. Evidence rows therefore store the explicit string ``"inf"``
    instead of relying on Python's non-standard extension.
    """
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "nan"
        return "inf" if value > 0 else "-inf"
    if isinstance(value, dict):
        return {k: _strict_json_nonfinite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strict_json_nonfinite(v) for v in value]
    return value


# ---------------------------------------------------------------------------
# Exit scan over closed 1m candles — pure
# ---------------------------------------------------------------------------

class ExitEvent:
    def __init__(self, ts_ms: int, price: float, reason: str,
                 missing: int, scanned_minutes: int) -> None:
        self.ts_ms = ts_ms
        self.price = price            # already slippage-adjusted
        self.reason = reason          # "sl" | "tp" | "time"
        self.missing = missing        # minutes with no candle inside the scan
        self.scanned_minutes = scanned_minutes

    def __repr__(self) -> str:  # pragma: no cover — debug aid
        return f"ExitEvent({self.reason}@{self.price} ts={self.ts_ms})"


def canonical_candle_rows(rows: Iterable[Tuple[Any, ...]]) -> List[Tuple[Any, ...]]:
    """Canonicalize candle timestamps to minute starts.

    Live ``candles_1m`` rows use the candle builder's close_time (minute end
    minus 1 ms), while older backfilled rows may already be minute-aligned.
    Flooring both forms to the minute gives the Liquidate.Fun scan/cadence
    arithmetic one canonical clock. When both forms exist for one minute the
    later raw row wins, which prefers the live close_time row over the older
    backfill duplicate.
    """
    by_minute: Dict[int, Tuple[Any, ...]] = {}
    for row in rows:
        minute = (int(row[0]) // MINUTE_MS) * MINUTE_MS
        by_minute[minute] = (minute, *row[1:])
    return [by_minute[minute] for minute in sorted(by_minute)]


def first_scan_minute(entry_ts_ms: int) -> int:
    """First 1m candle lying entirely at/after the entry. An entry inside a
    minute skips that candle: its high/low include prices from before the
    entry. Minute-aligned entries scan their own minute, as always."""
    return -(-int(entry_ts_ms) // MINUTE_MS) * MINUTE_MS


def scan_exit(position: Dict[str, Any],
              candles: Iterable[Tuple[int, float, float, float]],
              now_ms: int) -> Tuple[Optional[ExitEvent], int]:
    """Scan closed 1m candles for the position's exit.

    ``candles``: ascending ``(ts_ms, high, low, close)`` of CLOSED minutes,
    already filtered to ``ts >= first scanned minute`` by the caller.
    Returns (event or None, missing_count_in_window, max_gap_minutes).
    Never skips minutes: a gap is counted and the scan continues at the next
    available candle. ``max_gap_minutes`` is the longest contiguous run of
    missing minutes anywhere in the scanned window — the data_gap diagnostic.

    Scan order per minute: SL+TP same minute → SL; otherwise whichever hit.
    Time exit: first minute whose close (ts+60s) reaches entry+4h → close.
    """
    entry_ts = int(position["entry_ts_ms"])
    side = position["side"]
    sl = float(position["sl_price"])
    tp = float(position["tp_price"])
    first_minute = first_scan_minute(entry_ts)
    # M5 positions carry their own spec-written hold; M1–M4 rows predate the
    # column or leave it NULL and keep the frozen 4h. Per-position storage
    # means a spec change NEVER moves the exits of an already-open trade.
    hold_ms = position.get("hold_ms")
    if hold_ms is None or int(hold_ms) <= 0:
        hold_ms = int(TIME_EXIT_H * HOUR_MS)
    deadline_ms = entry_ts + int(hold_ms)
    missing = 0
    max_gap = 0
    scanned = 0
    # minutes with no candle must still count toward the scan window; the
    # caller gives us only existing candles, so gaps are detected by steps.
    # prev_ts is seeded one minute BEFORE the window so a gap at the start
    # counts too.
    prev_ts = first_minute - MINUTE_MS
    for ts, high, low, close in candles:
        if ts < first_minute:
            continue
        if ts + MINUTE_MS > now_ms:
            break  # minute not closed yet — no look-ahead, ever
        if ts - prev_ts > MINUTE_MS:
            gap = (ts - prev_ts) // MINUTE_MS - 1
            missing += gap
            max_gap = max(max_gap, gap)
        prev_ts = ts
        scanned += 1
        hit_sl = (low <= sl) if side == "long" else (high >= sl)
        hit_tp = (high >= tp) if side == "long" else (low <= tp)
        if hit_sl and hit_tp:
            return (ExitEvent(ts, exit_fill_price(sl, side), "sl", missing, scanned),
                    missing, max_gap)
        if hit_sl:
            return (ExitEvent(ts, exit_fill_price(sl, side), "sl", missing, scanned),
                    missing, max_gap)
        if hit_tp:
            return (ExitEvent(ts, exit_fill_price(tp, side), "tp", missing, scanned),
                    missing, max_gap)
        if ts + MINUTE_MS >= deadline_ms:
            return (ExitEvent(ts, exit_fill_price(close, side), "time", missing, scanned),
                    missing, max_gap)
    return None, missing, max_gap


def funding_boundaries(entry_ts_ms: int, exit_ts_ms: int) -> List[int]:
    """UTC hour boundaries crossed with the position open: ``entry < H <= exit``."""
    out: List[int] = []
    h = (entry_ts_ms // HOUR_MS) * HOUR_MS + HOUR_MS  # first boundary after entry
    while h <= exit_ts_ms:
        out.append(h)
        h += HOUR_MS
    return out


# ---------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------

class PaperLedger:
    """Own SQLite writer. All time injectable for tests."""

    def __init__(self, db_path: Path = DEFAULT_PAPER_DB,
                 now_ms: Callable[[], int] = lambda: int(time.time() * 1000)) -> None:
        self.db_path = Path(db_path)
        self._now_ms = now_ms
        self._con: Optional[sqlite3.Connection] = None

    def connect(self) -> sqlite3.Connection:
        if self._con is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._con = sqlite3.connect(str(self.db_path), timeout=10.0,
                                        isolation_level=None)
            self._con.row_factory = sqlite3.Row
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA synchronous=NORMAL")
            self._con.executescript(_SCHEMA)
            self._migrate()
            self._con.commit()
        return self._con

    def _migrate(self) -> None:
        """Additive-only migrations for paper.db files created before the
        phase-3.1 audit fixes. Never drops or rewrites anything."""
        adds = {
            "lf_positions": [("max_gap_min", "INTEGER NOT NULL DEFAULT 0"),
                              ("hold_ms", "INTEGER"),
                              ("agent_version", "TEXT")],
            "lf_trades": [("data_gap", "INTEGER NOT NULL DEFAULT 0"),
                          ("data_gap_min", "INTEGER NOT NULL DEFAULT 0"),
                          ("sl_price", "REAL"),
                          ("tp_price", "REAL"),
                          ("hold_ms", "INTEGER"),
                          ("agent_version", "TEXT")],
            "lf_model_state": [("verdict", "TEXT")],
            "lf_decisions": [("agent_version", "TEXT")],
        }
        for table, cols in adds.items():
            have = {r[1] for r in self._con.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols:
                if name not in have:
                    self._con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        for col in ("sl_price", "tp_price", "hold_ms"):
            self._con.execute(
                f"UPDATE lf_trades SET {col}=("
                f" SELECT {col} FROM lf_positions"
                f" WHERE lf_positions.id=lf_trades.position_id)"
                f" WHERE {col} IS NULL AND position_id IN (SELECT id FROM lf_positions)"
            )
        # The frozen one-position-per-model/symbol invariant is now enforced
        # by the database itself (multi-process: lf-paper and lf-m5 write to
        # the same file). Defensive: when an old paper.db already carries
        # duplicates the index is skipped and the conflict is reported —
        # experiment evidence is never rewritten to fit the index.
        dupes = list(self._con.execute(
            "SELECT model, symbol, COUNT(*) c FROM lf_positions"
            " WHERE status='open' GROUP BY model, symbol HAVING c > 1"))
        if dupes:
            logger.error("uq_lf_positions_open NOT created — pre-existing duplicate"
                         " open positions: %s", [(d[0], d[1], d[2]) for d in dupes])
        else:
            self._con.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_lf_positions_open"
                " ON lf_positions(model, symbol) WHERE status='open'")

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    # -- positions ------------------------------------------------------------

    def open_position(self, model: str, symbol: str, side: str,
                      entry_ts_ms: int, mid: float,
                      agent_version: Optional[str] = None,
                      sl_pct: Optional[float] = None,
                      tp_pct: Optional[float] = None,
                      hold_hours: Optional[float] = None) -> Optional[int]:
        """Open one paper position at the recorded mid. Enforces the frozen
        one-position-per-model/symbol rule: returns None when one is open.

        ``sl_pct``/``tp_pct``/``hold_hours`` default to the frozen prereg §3
        constants (M1–M4). M5 passes its spec-validated overrides, which are
        frozen INTO the position row — a later spec change never retroactively
        moves an open trade's exits (forward-only, prereg §M5)."""
        eff_sl = float(sl_pct) if sl_pct is not None else STOP_LOSS_PCT
        eff_tp = float(tp_pct) if tp_pct is not None else TAKE_PROFIT_PCT
        eff_hold_ms = (int(float(hold_hours) * HOUR_MS) if hold_hours is not None
                       else int(TIME_EXIT_H * HOUR_MS))
        fill = entry_fill_price(mid, side)
        qty = NOTIONAL_USD / fill
        row = {
            "model": model, "symbol": symbol, "side": side, "qty": qty,
            "notional_usd": NOTIONAL_USD, "entry_ts_ms": entry_ts_ms,
            "entry_mid": mid, "entry_price": fill,
            "sl_price": stop_price(fill, side, eff_sl),
            "tp_price": take_profit_price(fill, side, eff_tp),
            "entry_fee_usd": fee_usd(NOTIONAL_USD),
            "funding_usd": 0.0, "funding_events_json": "[]",
            "last_eval_ts_ms": entry_ts_ms, "missing_candles": 0,
            "hold_ms": eff_hold_ms,
            "agent_version": agent_version, "status": "open",
        }
        con = self.connect()
        # BEGIN IMMEDIATE: the check-then-insert is atomic across processes —
        # a concurrent opener blocks on the write lock instead of both passing
        # the check. The unique partial index is the final backstop: on the
        # impossible race the loser gets IntegrityError and refuses cleanly.
        con.execute("BEGIN IMMEDIATE")
        try:
            if con.execute(
                    "SELECT id FROM lf_positions WHERE model=? AND symbol=?"
                    " AND status='open' LIMIT 1", (model, symbol)).fetchone():
                con.execute("ROLLBACK")
                logger.warning("open_position refused: %s %s already open", model, symbol)
                return None
            cur = con.execute(
                "INSERT INTO lf_positions (model, symbol, side, qty, notional_usd,"
                " entry_ts_ms, entry_mid, entry_price, sl_price, tp_price,"
                " entry_fee_usd, funding_usd, funding_events_json, last_eval_ts_ms,"
                " missing_candles, hold_ms, agent_version, status)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                tuple(row.values()))
            con.execute("COMMIT")
            return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            con.execute("ROLLBACK")
            logger.warning("open_position refused by unique index: %s %s", model, symbol)
            return None
        except Exception:
            con.execute("ROLLBACK")
            raise

    def get_open_position(self, model: str, symbol: str) -> Optional[Dict[str, Any]]:
        row = self.connect().execute(
            "SELECT * FROM lf_positions WHERE model=? AND symbol=? AND status='open'"
            " ORDER BY id DESC LIMIT 1", (model, symbol)).fetchone()
        return dict(row) if row else None

    def open_positions(self, model: Optional[str] = None) -> List[Dict[str, Any]]:
        q = "SELECT * FROM lf_positions WHERE status='open'"
        args: Tuple[Any, ...] = ()
        if model:
            q += " AND model=?"
            args = (model,)
        return [dict(r) for r in self.connect().execute(q + " ORDER BY id", args).fetchall()]

    def close_position(self, position: Dict[str, Any], exit_ts_ms: int,
                       exit_price: float, exit_reason: str,
                       funding_usd: float, funding_events: List[Dict[str, Any]],
                       missing_candles: int, dry: bool = False,
                       data_gap_min: int = 0,
                       detail: Optional[Dict[str, Any]] = None) -> Optional[int]:
        """Close into lf_trades with full cost accounting. Returns trade id,
        or None when the position was already closed. ``data_gap_min`` is the
        longest contiguous candle hole (missing 1m minutes) the position
        crossed; strictly more than DATA_GAP_FLAG_MINUTES flags the trade —
        the fill rule never changes."""
        side = position["side"]
        qty = float(position["qty"])
        pnl_gross = gross_pnl(side, qty, float(position["entry_price"]), exit_price)
        # fee on the EXECUTED notional of this side — entry notional is the
        # fixed 1000 by construction; exit notional is qty × exit fill.
        exit_fee = fee_usd(qty * exit_price)
        pnl_net = (pnl_gross - float(position["entry_fee_usd"])
                   - exit_fee - funding_usd)
        con = self.connect()
        con.execute("BEGIN IMMEDIATE")
        try:
            transitioned = con.execute(
                "UPDATE lf_positions SET status='closed' WHERE id=? AND status='open'",
                (position["id"],)).rowcount
            if transitioned != 1:
                con.execute("ROLLBACK")
                logger.warning("close_position refused: position %s is not open",
                               position["id"])
                return None
            cur = con.execute(
                "INSERT INTO lf_trades (position_id, model, symbol, side, qty,"
                " notional_usd, entry_ts_ms, entry_mid, entry_price, sl_price,"
                " tp_price, hold_ms, exit_ts_ms,"
                " exit_price, exit_reason, entry_fee_usd, exit_fee_usd, funding_usd,"
                " pnl_gross_usd, pnl_net_usd, missing_candles, data_gap, data_gap_min,"
                " dry, agent_version, detail_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (position["id"], position["model"], position["symbol"], side, qty,
                 NOTIONAL_USD, position["entry_ts_ms"], position["entry_mid"],
                 position["entry_price"], position.get("sl_price"),
                 position.get("tp_price"), position.get("hold_ms"),
                 exit_ts_ms, exit_price, exit_reason,
                 position["entry_fee_usd"], exit_fee, funding_usd, pnl_gross,
                 pnl_net, missing_candles,
                 1 if data_gap_min > DATA_GAP_FLAG_MINUTES else 0, int(data_gap_min),
                 1 if dry else 0, position.get("agent_version"),
                 json.dumps(detail or {}, default=str)))
            con.execute("COMMIT")
            return int(cur.lastrowid)
        except Exception:
            con.execute("ROLLBACK")
            raise

    def update_position_carry(self, position_id: int, funding_usd: float,
                              events: List[Dict[str, Any]],
                              last_eval_ts_ms: int, missing: int,
                              max_gap_min: int = 0) -> None:
        """SET semantics, not additive: the candle scan re-walks the whole
        window from entry every cycle, so ``missing``/``max_gap_min`` are
        already lifetime totals — accumulating them would double-count."""
        con = self.connect()
        con.execute(
            "UPDATE lf_positions SET funding_usd=?, funding_events_json=?,"
            " last_eval_ts_ms=?, missing_candles=?, max_gap_min=? WHERE id=?",
            (funding_usd, json.dumps(events, default=str),
             last_eval_ts_ms, missing, max_gap_min, position_id))
        con.commit()

    # -- decisions / nav --------------------------------------------------------

    def record_decision(self, ts_ms: int, model: str, symbol: str,
                        decision: str, signal: Optional[float] = None,
                        theta: Optional[float] = None, dry: bool = False,
                        cause: Optional[str] = None,
                        detail: Optional[Dict[str, Any]] = None,
                        agent_version: Optional[str] = None) -> None:
        self.connect().execute(
            "INSERT INTO lf_decisions (ts_ms, model, symbol, decision, signal,"
            " theta, dry, cause, agent_version, detail_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ts_ms, model, symbol, decision, signal, theta,
             1 if dry else 0, cause, agent_version,
             json.dumps(detail or {}, default=str)))
        self.connect().commit()

    def record_nav(self, ts_ms: int, model: str, nav: float, realized: float,
                   unrealized: float, n_closed: int) -> None:
        self.connect().execute(
            "INSERT INTO lf_nav (ts_ms, model, nav, realized, unrealized, n_closed)"
            " VALUES (?,?,?,?,?,?)",
            (ts_ms, model, nav, realized, unrealized, n_closed))
        self.connect().commit()

    # -- model state --------------------------------------------------------------

    def get_state(self, model: str) -> Dict[str, Any]:
        row = self.connect().execute(
            "SELECT * FROM lf_model_state WHERE model=?", (model,)).fetchone()
        if row:
            return dict(row)
        now = self._now_ms()
        self.connect().execute(
            "INSERT OR IGNORE INTO lf_model_state (model, state, cause, since_ms,"
            " nav_peak, first_trade_ts_ms) VALUES (?,?,?,?,?,?)",
            (model, "running", "init", now, CAPITAL_PER_MODEL_USD, None))
        self.connect().commit()
        return {"model": model, "state": "running", "cause": "init", "since_ms": now,
                "nav_peak": CAPITAL_PER_MODEL_USD, "first_trade_ts_ms": None}

    def set_state(self, model: str, state: str, cause: Optional[str],
                  nav_peak: Optional[float] = None,
                  first_trade_ts_ms: Optional[int] = None,
                  verdict: Optional[str] = None) -> None:
        current = self.get_state(model)
        self.connect().execute(
            "UPDATE lf_model_state SET state=?, cause=?, since_ms=?, nav_peak=?,"
            " first_trade_ts_ms=?, verdict=? WHERE model=?",
            (state, cause, self._now_ms(),
             nav_peak if nav_peak is not None else current["nav_peak"],
             first_trade_ts_ms if first_trade_ts_ms is not None
             else current["first_trade_ts_ms"],
             verdict if verdict is not None else current.get("verdict"), model))
        self.connect().commit()

    def maturity_verdict(self, model: str) -> str:
        """§4 terminal verdict once the experiment clock expired and the
        book is flat. Never PASS: INCONCLUSIVO below 30 independent trades,
        SEM_KILL otherwise ('evidence for later screening'). KILL and key
        expiry reach their terminal states through their own paths before
        maturity ever evaluates."""
        n = self.n_indep(model)
        if n < MIN_N_INDEP_CONCLUSIVE:
            return "INCONCLUSIVO"
        return "SEM_KILL"

    # -- benchmark evidence ------------------------------------------------------

    def record_benchmark(self, model: str, ts_ms: int,
                         result: Dict[str, Any]) -> int:
        """Append one B1/B2 benchmark computation as immutable evidence.

        The flat columns keep the legacy B1 view queryable; ``result_json``
        is the full typed payload including both nested benchmark blocks.
        Append-only by design — corrections are new rows, never rewrites.
        """
        con = self.connect()
        cur = con.execute(
            "INSERT INTO lf_benchmarks (ts_ms, model, verdict, cause, real_pf,"
            " n_indep, n_replicas, p99, p95, percentile_of_real, result_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (int(ts_ms), model, result.get("verdict"), result.get("cause"),
             result.get("real_pf"), result.get("n_indep"),
             result.get("n_replicas"), result.get("p99"), result.get("p95"),
             result.get("percentile_of_real"),
             json.dumps(_strict_json_nonfinite(result), ensure_ascii=False,
                        default=str, allow_nan=False)))
        con.commit()
        return int(cur.lastrowid)

    def latest_benchmark(self, model: str) -> Optional[Dict[str, Any]]:
        """Newest benchmark result payload for one model, or None."""
        try:
            row = self.connect().execute(
                "SELECT result_json FROM lf_benchmarks WHERE model=?"
                " ORDER BY ts_ms DESC, id DESC LIMIT 1", (model,)).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        try:
            out = json.loads(row["result_json"])
        except Exception:
            return None
        return out if isinstance(out, dict) else None

    # -- accounting / kill evaluation --------------------------------------------

    def closed_trades(self, model: str) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.connect().execute(
            "SELECT * FROM lf_trades WHERE model=? AND dry=0 ORDER BY entry_ts_ms",
            (model,)).fetchall()]

    def realized_pnl(self, model: str) -> float:
        row = self.connect().execute(
            "SELECT COALESCE(SUM(pnl_net_usd), 0.0) s FROM lf_trades"
            " WHERE model=? AND dry=0", (model,)).fetchone()
        return float(row["s"])

    def n_indep(self, model: str) -> int:
        """Closed trades with no time overlap inside the same symbol. The
        one-position rule makes overlap impossible BY CONSTRUCTION; this
        count additionally verifies it — an overlap, if one ever appears,
        is excluded, not hidden."""
        trades = self.closed_trades(model)
        counted = 0
        last_exit_by_symbol: Dict[str, int] = {}
        for t in trades:
            sym = t["symbol"]
            prev_exit = last_exit_by_symbol.get(sym)
            if prev_exit is not None and int(t["entry_ts_ms"]) < prev_exit:
                continue  # overlap inside the same symbol — not independent
            counted += 1
            last_exit_by_symbol[sym] = max(int(t["exit_ts_ms"]),
                                           prev_exit or 0)
        return counted

    def pf_net(self, model: str) -> Optional[float]:
        """Net profit factor over closed trades. None when no losses yet —
        the kill needs n_indep anyway, so undefined PF never triggers it."""
        trades = self.closed_trades(model)
        wins = sum(float(t["pnl_net_usd"]) for t in trades
                   if float(t["pnl_net_usd"]) > 0)
        losses = sum(float(t["pnl_net_usd"]) for t in trades
                     if float(t["pnl_net_usd"]) < 0)
        if losses == 0:
            return None
        return wins / abs(losses)

    def nav_now(self, model: str, marks: Optional[Dict[str, float]] = None
                ) -> Tuple[float, float, float]:
        """(nav, realized, unrealized) — unrealized marked at the mids given
        (freshest available; freshness is the caller's concern)."""
        realized = self.realized_pnl(model)
        unrealized = 0.0
        for pos in self.open_positions(model):
            mid = (marks or {}).get(pos["symbol"])
            if mid is None:
                continue  # no mark — carry at zero unrealized, honest
            unrealized += gross_pnl(pos["side"], float(pos["qty"]),
                                    float(pos["entry_price"]), mid)
        return CAPITAL_PER_MODEL_USD + realized + unrealized, realized, unrealized

    def update_nav_peak(self, model: str, nav: float) -> float:
        st = self.get_state(model)
        peak = max(float(st["nav_peak"]), nav)
        if peak != float(st["nav_peak"]):
            self.connect().execute(
                "UPDATE lf_model_state SET nav_peak=? WHERE model=?", (peak, model))
            self.connect().commit()
        return peak

    def drawdown_frac(self, model: str, nav: float) -> float:
        peak = self.update_nav_peak(model, nav)
        return (peak - nav) / CAPITAL_PER_MODEL_USD

    def evaluate_kills(self, model: str, nav: float) -> Optional[str]:
        """Returns the kill cause when a criterion fires, else None.
        Key expiry is handled by the daemon (needs health rows)."""
        dd = self.drawdown_frac(model, nav)
        if dd >= KILL_DD_FRAC:
            return f"kill_dd:{dd:.3f}"
        n = self.n_indep(model)
        if n >= KILL_N_INDEP:
            pf = self.pf_net(model)
            if pf is not None and pf <= KILL_PF_NET:
                return f"kill_pf:n{n}_pf{pf:.3f}"
        return None

    # -- cross-symbol overlap clusters (§4 diagnostic, not a criterion) ---------

    def overlap_clusters(self, model: str) -> Dict[str, Any]:
        """Conservative count of temporal overlap clusters ACROSS symbols —
        diagnostic required by §4, never a kill input. A cluster is a maximal
        run of trades (any symbols) whose time intervals chain-overlap and
        which spans at least two distinct symbols."""
        trades = self.closed_trades(model)
        if not trades:
            return {"clusters": 0, "trades_in_clusters": 0}
        events = sorted((int(t["entry_ts_ms"]), int(t["exit_ts_ms"]), t["symbol"], t["id"])
                        for t in trades)
        clusters: List[Dict[str, Any]] = []
        cur_end = events[0][1]
        cur: List[tuple] = [events[0]]
        for e in events[1:]:
            if e[0] <= cur_end:
                cur.append(e)
                cur_end = max(cur_end, e[1])
            else:
                clusters.append(cur)
                cur = [e]
                cur_end = e[1]
        clusters.append(cur)
        multi = [c for c in clusters
                 if len(c) > 1 and len({e[2] for e in c}) > 1]
        return {"clusters": len(multi),
                "trades_in_clusters": sum(len(c) for c in multi)}

    def data_gap_stats(self, model: str) -> Dict[str, Any]:
        """§3.1 diagnostic: how many closed trades crossed a candle hole
        longer than DATA_GAP_FLAG_MINUTES, and the worst hole seen. Never a
        kill or verdict input — fill rules are unchanged by gaps."""
        trades = self.closed_trades(model)
        flagged = [t for t in trades if int(t["data_gap"] or 0) == 1]
        worst = max((int(t["data_gap_min"] or 0) for t in trades), default=0)
        return {"trades_with_data_gap": len(flagged),
                "total_trades": len(trades),
                "max_gap_min": worst}
