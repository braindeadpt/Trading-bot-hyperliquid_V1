"""M5 feature registry — the CLOSED list of numeric features a spec may use.

Feature sources allowed by the owner directive (2026-12-19):
- ``agent_json`` fragment fields of the recorder rows (snapshot / hl_orders /
  carry — the same fixed package the M4 agent sees);
- S1/S2/S3 — computed from those same fragments with the frozen math of
  ``signals.py``;
- the bot's own recorded Hyperliquid 1m candles and aggregations over them;
- funding (LF carry rates + snapshot funding);
- clock time at t — utc_hour / utc_weekday / session / min_to_funding_reset
  (owner directive 2026-12-22); pure functions of t_ms, structurally
  incapable of look-ahead.

Point-in-time contract — identical for live trading and backtests:
- a recorder row is visible at ``t`` only when ``ts_fetch_ms <= t`` (it
  existed) AND ``meta.as_of <= t`` (no look-ahead);
- freshness per source, same as the M4 package: snapshot 15 min and
  hl_orders 30 min measured from ``as_of``; carry 70 min from collection
  (Emenda 1);
- rows with ok=0 (alerts/missing/degraded) never produce features;
- a 1m candle is visible only when closed: ``ts + 60s <= t``;
- anything missing/stale yields None, and a None feature makes every
  condition false — the conservative direction, no invented numbers.

``FeatureSource`` abstracts the data backend: ``SqlFeatureSource`` reads
live SQLite read-only connections; ``MemoryFeatureSource`` serves preloaded
in-memory series for fast backtests. ``compute_features`` is the single
computation path for both, so live and backtest can never diverge.
"""
from __future__ import annotations

import bisect
import json
import logging
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..models import (
    FRESHNESS_CARRY_AGENT_MS,
    FRESHNESS_HL_ORDERS_MS,
    FRESHNESS_SNAPSHOT_MS,
)
from ..signals import (
    s1_order_imbalance,
    s2_liquidation_imbalance,
    s3_funding_dispersion,
)

logger = logging.getLogger(__name__)

MINUTE_MS = 60_000
HOUR_MS = 3_600_000

# Freshness for the candle-derived features: a boundary candle older than
# this relative to its exact lookback boundary invalidates the feature.
BOUNDARY_TOLERANCE_MS = 5 * MINUTE_MS
# Aggregations need at least this fraction of expected closed minutes.
MIN_COVERAGE_FRAC = 0.8


# ---------------------------------------------------------------------------
# Feature sources
# ---------------------------------------------------------------------------

class FeatureSource:
    """Point-in-time data access. Interface only."""

    def snapshot_fragment(self, coin: str, t_ms: int) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def hl_orders_fragment(self, coin: str, t_ms: int) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def carry_fragment(self, coin: str, t_ms: int) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def candles(self, coin: str, from_ms: int, to_ms: int) -> List[Tuple[int, float, float, float, float]]:
        """Closed 1m candles as (ts_ms, open, high, low, close) plus volume:
        actually (ts, open, high, low, close, volume), ascending."""
        raise NotImplementedError


def _parse_iso_ms(text: Any) -> Optional[int]:
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        from datetime import datetime, timezone
        t = text.strip()
        if t.endswith("Z"):
            t = t[:-1] + "+00:00"
        parsed = datetime.fromisoformat(t)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)
    except Exception:
        return None


def _row_visible(row_ts_fetch_ms: int, as_of: Any, t_ms: int,
                 freshness_ms: int, freshness_basis: str) -> bool:
    """The single visibility+freshness rule, shared by every LF table."""
    if int(row_ts_fetch_ms) > t_ms:
        return False  # row did not exist yet
    as_of_ms = _parse_iso_ms(as_of)
    if as_of_ms is None or as_of_ms > t_ms:
        return False  # missing or look-ahead as_of
    if freshness_basis == "collection":
        age = t_ms - int(row_ts_fetch_ms)
    else:
        age = t_ms - as_of_ms
    return age <= freshness_ms


class SqlFeatureSource(FeatureSource):
    """Live read-only SQLite access — recorder.db + bot.db."""

    def __init__(self, recorder_db: Path, bot_db: Path) -> None:
        self._rec_path = Path(recorder_db)
        self._bot_path = Path(bot_db)
        self._rec: Optional[sqlite3.Connection] = None
        self._bot: Optional[sqlite3.Connection] = None

    def _ro(self, path: Path) -> Optional[sqlite3.Connection]:
        if not path.exists():
            return None
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
            con.row_factory = sqlite3.Row
            return con
        except sqlite3.Error:
            return None

    def _recorder(self) -> Optional[sqlite3.Connection]:
        if self._rec is None:
            self._rec = self._ro(self._rec_path)
        return self._rec

    def _botdb(self) -> Optional[sqlite3.Connection]:
        if self._bot is None:
            self._bot = self._ro(self._bot_path)
        return self._bot

    def close(self) -> None:
        for con in (self._rec, self._bot):
            if con is not None:
                try:
                    con.close()
                except Exception:  # noqa: BLE001
                    pass
        self._rec = self._bot = None

    def _fragment(self, table: str, coin: str, t_ms: int,
                  freshness_ms: int, basis: str) -> Optional[Dict[str, Any]]:
        con = self._recorder()
        if con is None:
            return None
        try:
            rows = con.execute(
                f"SELECT ts_fetch_ms, as_of, agent_json FROM {table}"
                f" WHERE coin=? AND ok=1 AND ts_fetch_ms<=?"
                f" ORDER BY ts_fetch_ms DESC LIMIT 1", (coin, t_ms)).fetchone()
        except sqlite3.Error:
            return None
        if rows is None or not rows["agent_json"]:
            return None
        if not _row_visible(int(rows["ts_fetch_ms"]), rows["as_of"], t_ms,
                            freshness_ms, basis):
            return None
        try:
            frag = json.loads(rows["agent_json"])
        except Exception:
            return None
        return frag if isinstance(frag, dict) else None

    def snapshot_fragment(self, coin: str, t_ms: int) -> Optional[Dict[str, Any]]:
        return self._fragment("snapshot_cycles", coin, t_ms,
                              FRESHNESS_SNAPSHOT_MS, "as_of")

    def hl_orders_fragment(self, coin: str, t_ms: int) -> Optional[Dict[str, Any]]:
        return self._fragment("hl_orders_cycles", coin, t_ms,
                              FRESHNESS_HL_ORDERS_MS, "as_of")

    def carry_fragment(self, coin: str, t_ms: int) -> Optional[Dict[str, Any]]:
        return self._fragment("carry_cycles", coin, t_ms,
                              FRESHNESS_CARRY_AGENT_MS, "collection")

    def candles(self, coin: str, from_ms: int, to_ms: int) -> List[Tuple[int, float, float, float, float, float]]:
        con = self._botdb()
        if con is None:
            return []
        try:
            rows = con.execute(
                "SELECT timestamp_ms, open, high, low, close, volume"
                " FROM candles_1m WHERE symbol=? AND timestamp_ms>=? AND timestamp_ms<?"
                " ORDER BY timestamp_ms", (coin, from_ms, to_ms)).fetchall()
            return [(int(r["timestamp_ms"]), float(r["open"]), float(r["high"]),
                     float(r["low"]), float(r["close"]), float(r["volume"]))
                    for r in rows]
        except sqlite3.Error:
            return []


class MemoryFeatureSource(FeatureSource):
    """Preloaded in-memory series for backtests — same visibility rules."""

    def __init__(self) -> None:
        # per coin: sorted lists of (ts_fetch_ms, as_of_ms, fragment)
        self.snapshot_rows: Dict[str, List[Tuple[int, int, Dict[str, Any]]]] = {}
        self.hl_orders_rows: Dict[str, List[Tuple[int, int, Dict[str, Any]]]] = {}
        self.carry_rows: Dict[str, List[Tuple[int, int, Dict[str, Any]]]] = {}
        # per coin: sorted arrays of candle tuples + parallel ts index
        self.candle_rows: Dict[str, List[Tuple[int, float, float, float, float, float]]] = {}
        self._candle_ts: Dict[str, List[int]] = {}
        self._series_ts: Dict[int, List[int]] = {}

    def load_candles(self, coin: str,
                     rows: List[Tuple[int, float, float, float, float, float]]) -> None:
        self.candle_rows[coin] = sorted(rows, key=lambda r: r[0])
        self._candle_ts[coin] = [r[0] for r in self.candle_rows[coin]]

    def _ts_cache(self, rows: List[Tuple[int, int, Dict[str, Any]]]) -> List[int]:
        key = id(rows)
        cached = self._series_ts.get(key)
        if cached is None or len(cached) != len(rows):
            cached = [r[0] for r in rows]
            self._series_ts[key] = cached
        return cached

    def _pick(self, rows: List[Tuple[int, int, Dict[str, Any]]], t_ms: int,
              freshness_ms: int, basis: str) -> Optional[Dict[str, Any]]:
        if not rows:
            return None
        idx = bisect.bisect_right(self._ts_cache(rows), t_ms) - 1
        if idx < 0:
            return None
        ts_fetch, as_of_ms, frag = rows[idx]
        # rows are stored with as_of already parsed; visibility mirrors SQL
        if ts_fetch > t_ms or as_of_ms > t_ms:
            return None
        age = t_ms - (ts_fetch if basis == "collection" else as_of_ms)
        if age > freshness_ms:
            return None
        return frag

    def snapshot_fragment(self, coin: str, t_ms: int) -> Optional[Dict[str, Any]]:
        return self._pick(self.snapshot_rows.get(coin, []), t_ms,
                          FRESHNESS_SNAPSHOT_MS, "as_of")

    def hl_orders_fragment(self, coin: str, t_ms: int) -> Optional[Dict[str, Any]]:
        return self._pick(self.hl_orders_rows.get(coin, []), t_ms,
                          FRESHNESS_HL_ORDERS_MS, "as_of")

    def carry_fragment(self, coin: str, t_ms: int) -> Optional[Dict[str, Any]]:
        return self._pick(self.carry_rows.get(coin, []), t_ms,
                          FRESHNESS_CARRY_AGENT_MS, "collection")

    def candles(self, coin: str, from_ms: int, to_ms: int) -> List[Tuple[int, float, float, float, float, float]]:
        rows = self.candle_rows.get(coin, [])
        if not rows:
            return []
        ts = self._candle_ts[coin]
        lo = bisect.bisect_left(ts, from_ms)
        hi = bisect.bisect_left(ts, to_ms)
        return rows[lo:hi]


def load_memory_source(recorder_db: Path, bot_db: Path, coins: Tuple[str, ...],
                       from_ms: int, to_ms: int) -> MemoryFeatureSource:
    """Preload one backtest window into a MemoryFeatureSource (read-only)."""
    src = MemoryFeatureSource()
    rec = None
    try:
        rec = sqlite3.connect(f"file:{recorder_db}?mode=ro", uri=True, timeout=5.0)
        rec.row_factory = sqlite3.Row
    except sqlite3.Error:
        rec = None
    if rec is not None:
        try:
            for coin in coins:
                for table, attr in (("snapshot_cycles", "snapshot_rows"),
                                    ("hl_orders_cycles", "hl_orders_rows"),
                                    ("carry_cycles", "carry_rows")):
                    try:
                        rows = rec.execute(
                            f"SELECT ts_fetch_ms, as_of, agent_json FROM {table}"
                            f" WHERE coin=? AND ok=1 AND ts_fetch_ms<=? AND agent_json IS NOT NULL"
                            f" ORDER BY ts_fetch_ms", (coin, to_ms)).fetchall()
                    except sqlite3.Error:
                        rows = []
                    series: List[Tuple[int, int, Dict[str, Any]]] = []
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
                    getattr(src, attr)[coin] = series
        finally:
            rec.close()
    bot = None
    try:
        bot = sqlite3.connect(f"file:{bot_db}?mode=ro", uri=True, timeout=5.0)
        bot.row_factory = sqlite3.Row
    except sqlite3.Error:
        bot = None
    if bot is not None:
        try:
            for coin in coins:
                try:
                    rows = bot.execute(
                        "SELECT timestamp_ms, open, high, low, close, volume"
                        " FROM candles_1m WHERE symbol=? AND timestamp_ms>=? AND timestamp_ms<?"
                        " ORDER BY timestamp_ms", (coin, from_ms, to_ms)).fetchall()
                    src.load_candles(coin, [(int(r["timestamp_ms"]), float(r["open"]),
                                             float(r["high"]), float(r["low"]),
                                             float(r["close"]), float(r["volume"]))
                                            for r in rows])
                except sqlite3.Error:
                    src.load_candles(coin, [])
        finally:
            bot.close()
    return src


# ---------------------------------------------------------------------------
# Numeric extraction helpers
# ---------------------------------------------------------------------------

def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    return None


def _path(payload: Dict[str, Any], *parts: str) -> Any:
    cur: Any = payload
    for part in parts:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


# ---------------------------------------------------------------------------
# The closed registry
# ---------------------------------------------------------------------------

def _safe_div(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None or b == 0:
        return None
    return a / b


def compute_lf_features(snapshot: Optional[Dict[str, Any]],
                        hl_orders: Optional[Dict[str, Any]],
                        carry: Optional[Dict[str, Any]]) -> Dict[str, Optional[float]]:
    """LF/fragment-derived features. Pure — total functions, None on gaps."""
    out: Dict[str, Optional[float]] = {}
    snap = snapshot or {}
    orders = hl_orders or {}
    carr = carry or {}

    out["lf_price_chg_1h_pct"] = _num(_path(snap, "price", "chg_1h"))
    out["lf_price_chg_24h_pct"] = _num(_path(snap, "price", "chg_24h"))
    liq1l = _num(_path(snap, "liquidations", "1h", "long_usd"))
    liq1s = _num(_path(snap, "liquidations", "1h", "short_usd"))
    out["lf_liq_long_1h_usd"] = liq1l
    out["lf_liq_short_1h_usd"] = liq1s
    out["lf_liq_imbalance_1h_usd"] = (liq1l - liq1s) if (liq1l is not None and liq1s is not None) else None
    out["lf_liq_long_24h_usd"] = _num(_path(snap, "liquidations", "24h", "long_usd"))
    out["lf_liq_short_24h_usd"] = _num(_path(snap, "liquidations", "24h", "short_usd"))
    out["lf_perp_net_5m_usd"] = _num(_path(snap, "taker_flow", "5m", "perp_net_usd"))
    out["lf_perp_net_1h_usd"] = _num(_path(snap, "taker_flow", "1h", "perp_net_usd"))
    out["lf_spot_net_1h_usd"] = _num(_path(snap, "taker_flow", "1h", "spot_net_usd"))
    out["lf_coinbase_premium_bps"] = _num(_path(snap, "taker_flow", "1h", "coinbase_premium_bps"))
    out["lf_oi_chg_1h"] = _num(_path(snap, "open_interest", "chg_1h"))
    out["lf_oi_chg_24h"] = _num(_path(snap, "open_interest", "chg_24h"))
    out["lf_funding_pct"] = _num(snap.get("funding_pct"))
    out["lf_accounts_long_pct"] = _num(snap.get("accounts_long_pct"))
    bid = _num(_path(snap, "depth_within_50bp", "bid_usd"))
    ask = _num(_path(snap, "depth_within_50bp", "ask_usd"))
    out["lf_depth_bid_usd"] = bid
    out["lf_depth_ask_usd"] = ask
    denom = (bid + ask) if (bid is not None and ask is not None) else None
    out["lf_depth_imbalance"] = ((bid - ask) / denom) if (denom and denom > 0) else None  # type: ignore[operator]
    out["lf_liqmap_shorts_above_usd"] = _num(_path(snap, "liquidation_map", "shorts_above_usd"))
    out["lf_liqmap_longs_below_usd"] = _num(_path(snap, "liquidation_map", "longs_below_usd"))
    out["lf_dvol"] = _num(_path(snap, "options", "dvol"))
    out["lf_front_atm_iv"] = _num(_path(snap, "options", "front_atm_iv"))

    ffb = "forced_flow_within_band"
    buy_t = _num(_path(orders, ffb, "buy_triggers_usd"))
    sell_t = _num(_path(orders, ffb, "sell_triggers_usd"))
    out["lf_buy_triggers_usd"] = buy_t
    out["lf_sell_triggers_usd"] = sell_t
    out["lf_trigger_imbalance_usd"] = (buy_t - sell_t) if (buy_t is not None and sell_t is not None) else None
    out["lf_resting_bids_usd"] = _num(_path(orders, ffb, "resting_bids_usd"))
    out["lf_resting_asks_usd"] = _num(_path(orders, ffb, "resting_asks_usd"))

    out["lf_funding_gap_8h_pct"] = _num(_path(carr, "summary", "gap_8h_pct"))
    out["lf_funding_median_8h_pct"] = _num(_path(carr, "summary", "median_8h_pct"))
    hl_rate: Optional[float] = None
    exchanges = carr.get("exchanges")
    if isinstance(exchanges, list):
        for entry in exchanges:
            if isinstance(entry, dict) and entry.get("exchange") == "Hyperliquid":
                hl_rate = _num(entry.get("rate_8h_pct"))
                break
    out["lf_hl_rate_8h_pct"] = hl_rate

    # S1/S2/S3 — frozen signal math over the same fragments
    oi_hl: Optional[float] = None
    venues = _path(snap, "open_interest", "venues")
    if isinstance(venues, list):
        for v in venues:
            if isinstance(v, dict) and v.get("venue") == "Hyperliquid":
                oi_hl = _num(v.get("usd"))
                break
    out["s1"] = s1_order_imbalance(buy_t, sell_t, oi_hl)
    out["s2"] = s2_liquidation_imbalance(liq1l, liq1s, _num(_path(snap, "open_interest", "all_exchanges_usd")))
    s3res = s3_funding_dispersion(carr.get("exchanges") if isinstance(carr, dict) else None)
    out["s3"] = s3res.value
    return out


def compute_candle_features(candles: List[Tuple[int, float, float, float, float, float]],
                            t_ms: int) -> Dict[str, Optional[float]]:
    """HL 1m-candle aggregations. ``candles`` must already cover at least the
    longest lookback window before ``t`` ascending; only closed minutes count.
    Index-based (bisect) — backtests call this once per grid slot per coin."""
    out: Dict[str, Optional[float]] = {}
    ts_index = [c[0] for c in candles]
    # closed minutes only: candle at ts is closed iff ts + 60s <= t
    last_closed = bisect.bisect_right(ts_index, t_ms - MINUTE_MS) - 1
    if last_closed < 0:
        return {name: None for name in CANDLE_FEATURE_NAMES}
    closed = candles[:last_closed + 1]
    closed_ts = ts_index[:last_closed + 1]

    def close_at_or_before(boundary_ms: int) -> Optional[Tuple[int, float]]:
        idx = bisect.bisect_right(closed_ts, boundary_ms) - 1
        if idx < 0:
            return None
        return closed[idx][0], closed[idx][4]

    last_close = closed[-1][4]

    def ret(window_ms: int) -> Optional[float]:
        boundary = t_ms - window_ms
        ref = close_at_or_before(boundary)
        if ref is None or ref[0] < boundary - BOUNDARY_TOLERANCE_MS:
            return None
        if ref[1] <= 0 or last_close <= 0:
            return None
        return (last_close / ref[1] - 1.0) * 100.0

    def window_candles(window_ms: int) -> List[Tuple[int, float, float, float, float, float]]:
        start = t_ms - window_ms
        lo = bisect.bisect_left(closed_ts, start)
        return closed[lo:]

    def coverage(ws: List[Any], window_ms: int) -> bool:
        expected = window_ms // MINUTE_MS
        return len(ws) >= int(expected * MIN_COVERAGE_FRAC)

    def vol(window_ms: int) -> Optional[float]:
        ws = window_candles(window_ms)
        if not coverage(ws, window_ms) or len(ws) < 3:
            return None
        rets: List[float] = []
        for prev, cur in zip(ws, ws[1:]):
            if prev[4] > 0 and cur[4] > 0:
                rets.append(math.log(cur[4] / prev[4]))
        if len(rets) < 2:
            return None
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        return math.sqrt(var) * 100.0  # per-minute stdev in pct — relative scale

    def rng(window_ms: int) -> Optional[float]:
        ws = window_candles(window_ms)
        if not coverage(ws, window_ms):
            return None
        hi = max(c[2] for c in ws)
        lo = min(c[3] for c in ws)
        if lo <= 0 or last_close <= 0:
            return None
        return (hi - lo) / last_close * 100.0

    def volume_usd(window_ms: int) -> Optional[float]:
        ws = window_candles(window_ms)
        if not coverage(ws, window_ms):
            return None
        return sum(c[5] * c[4] for c in ws)  # coin volume × close ≈ USD

    out["hl_ret_15m_pct"] = ret(15 * MINUTE_MS)
    out["hl_ret_1h_pct"] = ret(HOUR_MS)
    out["hl_ret_4h_pct"] = ret(4 * HOUR_MS)
    out["hl_ret_24h_pct"] = ret(24 * HOUR_MS)
    out["hl_vol_1h_pct"] = vol(HOUR_MS)
    out["hl_vol_4h_pct"] = vol(4 * HOUR_MS)
    out["hl_range_1h_pct"] = rng(HOUR_MS)
    out["hl_volume_1h_usd"] = volume_usd(HOUR_MS)
    return out


# ---------------------------------------------------------------------------
# Time features — pure functions of t_ms (owner directive 2026-12-22).
# By construction they can never look ahead: the clock at t is knowable at t
# and depends on no market data at all. They are available in live trading
# and backtests identically because compute_features is the single path.
#
# ``session`` encodes the overlapping trading sessions as an ordinal in
# chronological order — the spec operators are pure inequalities (gt/gte/lt/
# lte), and this ordering makes every session membership test expressible as
# one contiguous range:
#   0 = no session        — [21:00, 24:00) UTC
#   1 = asia only         — [00:00, 07:00) UTC
#   2 = asia + europe     — [07:00, 08:00) UTC   (overlap, own value)
#   3 = europe only       — [08:00, 13:30) UTC
#   4 = europe + us       — [13:30, 16:00) UTC   (overlap, own value)
#   5 = us only           — [16:00, 21:00) UTC
#   asia 00:00–08:00 · europe 07:00–16:00 · us 13:30–21:00 UTC, half-open.
#   asia active ⟺ 1<=v<=2 · europe active ⟺ 2<=v<=4 · us active ⟺ v>=4.
#
# ``min_to_funding_reset`` is minutes (float) until the next STRICTLY future
# funding boundary at 00/08/16 UTC — range (0, 480]; exactly at a boundary
# the next reset is 8 h ahead, so the value is 480, not 0.
FUNDING_BOUNDARY_HOURS_UTC: Tuple[int, ...] = (0, 8, 16)


def compute_time_features(t_ms: int) -> Dict[str, float]:
    """Clock features at time t — pure function of t_ms, zero look-ahead."""
    dt = datetime.fromtimestamp(t_ms / 1000, tz=timezone.utc)
    minute_of_day = dt.hour * 60 + dt.minute + dt.second / 60 + dt.microsecond / 60e6
    asia = 0 <= minute_of_day < 8 * 60
    europe = 7 * 60 <= minute_of_day < 16 * 60
    us = 13 * 60 + 30 <= minute_of_day < 21 * 60
    if asia and europe:
        session = 2.0
    elif europe and us:
        session = 4.0
    elif asia:
        session = 1.0
    elif europe:
        session = 3.0
    elif us:
        session = 5.0
    else:
        session = 0.0
    midnight_ms = int(datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp() * 1000)
    candidates = [
        midnight_ms + h * HOUR_MS + day * 24 * HOUR_MS
        for day in (0, 1) for h in FUNDING_BOUNDARY_HOURS_UTC
    ]
    next_boundary = min(b for b in candidates if b > t_ms)
    return {
        "utc_hour": float(dt.hour),
        "utc_weekday": float(dt.weekday()),  # Monday 0 .. Sunday 6
        "session": session,
        "min_to_funding_reset": (next_boundary - t_ms) / MINUTE_MS,
    }


TIME_FEATURE_NAMES: Tuple[str, ...] = (
    "utc_hour", "utc_weekday", "session", "min_to_funding_reset",
)


LF_FEATURE_NAMES: Tuple[str, ...] = (
    "lf_price_chg_1h_pct", "lf_price_chg_24h_pct",
    "lf_liq_long_1h_usd", "lf_liq_short_1h_usd", "lf_liq_imbalance_1h_usd",
    "lf_liq_long_24h_usd", "lf_liq_short_24h_usd",
    "lf_perp_net_5m_usd", "lf_perp_net_1h_usd", "lf_spot_net_1h_usd",
    "lf_coinbase_premium_bps", "lf_oi_chg_1h", "lf_oi_chg_24h",
    "lf_funding_pct", "lf_accounts_long_pct",
    "lf_depth_bid_usd", "lf_depth_ask_usd", "lf_depth_imbalance",
    "lf_liqmap_shorts_above_usd", "lf_liqmap_longs_below_usd",
    "lf_dvol", "lf_front_atm_iv",
    "lf_buy_triggers_usd", "lf_sell_triggers_usd", "lf_trigger_imbalance_usd",
    "lf_resting_bids_usd", "lf_resting_asks_usd",
    "lf_funding_gap_8h_pct", "lf_funding_median_8h_pct", "lf_hl_rate_8h_pct",
    "s1", "s2", "s3",
)

CANDLE_FEATURE_NAMES: Tuple[str, ...] = (
    "hl_ret_15m_pct", "hl_ret_1h_pct", "hl_ret_4h_pct", "hl_ret_24h_pct",
    "hl_vol_1h_pct", "hl_vol_4h_pct", "hl_range_1h_pct", "hl_volume_1h_usd",
)

#: The closed registry — validate_spec accepts exactly these names.
FEATURE_NAMES: Tuple[str, ...] = LF_FEATURE_NAMES + CANDLE_FEATURE_NAMES + TIME_FEATURE_NAMES

#: Longest candle lookback any feature needs (drives backtest preloading).
MAX_LOOKBACK_MS = 24 * HOUR_MS


def compute_features(source: FeatureSource, coin: str, t_ms: int) -> Dict[str, Optional[float]]:
    """The single feature computation path — live and backtest identical."""
    snap = source.snapshot_fragment(coin, t_ms)
    orders = source.hl_orders_fragment(coin, t_ms)
    carry = source.carry_fragment(coin, t_ms)
    out = compute_lf_features(snap, orders, carry)
    candles = source.candles(coin, t_ms - MAX_LOOKBACK_MS - MINUTE_MS, t_ms + MINUTE_MS)
    out.update(compute_candle_features(candles, t_ms))
    out.update(compute_time_features(t_ms))
    # guarantee every registry key exists, None when uncomputable
    return {name: out.get(name) for name in FEATURE_NAMES}
