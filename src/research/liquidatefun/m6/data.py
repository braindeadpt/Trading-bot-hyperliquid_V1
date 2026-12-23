"""M6 minute data collection and fixed input package assembly.

The collector reads only public Hyperliquid market data plus the bot's own
recorded candles/liquidation events. It persists compact derived metrics —
never raw order books. LF recorder fragments are assembled through the M4
reader, so their ``as_of <= t`` and freshness discipline remains shared.
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..agent_input import assemble_agent_input, canonical_json, sha256_text
from ..hl_mids import post_info
from ..models import COINS
from ..paper import canonical_candle_rows, fee_usd, gross_pnl
from .agent import INPUT_VERSION
from .lf_context import (
    CATALYSTS_STALE_MS,
    CONTEXT_STALE_MS,
    NEWS_STALE_MS,
    cap_lf_context,
    source_view,
)
from .store import M6Store

logger = logging.getLogger(__name__)

MINUTE_MS = 60_000
L2_WEIGHT = 2.0
META_WEIGHT = 20.0
ALLMIDS_WEIGHT = 2.0


class HlPublicClient:
    """Typed public-HL client used by M6. Methods return ``(payload, bytes)``."""

    def __init__(self, timeout_s: float = 10.0, opener=None) -> None:
        self.timeout_s = float(timeout_s)
        self.opener = opener

    def fetch_l2_book(self, coin: str):
        return post_info({"type": "l2Book", "coin": coin},
                         self.timeout_s, self.opener)

    def fetch_meta_and_asset_ctxs(self):
        return post_info({"type": "metaAndAssetCtxs"},
                         self.timeout_s, self.opener)

    def fetch_all_mids(self):
        return post_info({"type": "allMids"}, self.timeout_s, self.opener)


def _float(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _levels(payload: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    levels = payload.get("levels") if isinstance(payload, dict) else None
    if not isinstance(levels, list) or len(levels) < 2:
        return [], []
    bids = [x for x in levels[0] if isinstance(x, dict)] if isinstance(levels[0], list) else []
    asks = [x for x in levels[1] if isinstance(x, dict)] if isinstance(levels[1], list) else []
    return bids, asks


def compute_book_metrics(book: Dict[str, Any], fallback_mid: Optional[float] = None) -> Dict[str, Any]:
    """Compact top-of-book/depth metrics from one public l2Book payload."""
    bids, asks = _levels(book)
    best_bid = _float(bids[0].get("px")) if bids else None
    best_ask = _float(asks[0].get("px")) if asks else None
    if best_bid is not None and best_ask is not None:
        mid = (best_bid + best_ask) / 2.0
        spread_bps = max(0.0, (best_ask - best_bid) / mid * 10_000.0) if mid > 0 else None
    else:
        mid = fallback_mid
        spread_bps = None
    out: Dict[str, Any] = {
        "mid": mid,
        "spread_bps": spread_bps,
        "book_bid_levels": len(bids),
        "book_ask_levels": len(asks),
    }
    if mid is None or mid <= 0:
        return out

    def depth(side_rows: List[Dict[str, Any]], bps: int, bid_side: bool) -> float:
        limit = mid * (1.0 - bps / 10_000.0) if bid_side else mid * (1.0 + bps / 10_000.0)
        total = 0.0
        for row in side_rows:
            px = _float(row.get("px"))
            sz = _float(row.get("sz"))
            if px is None or sz is None:
                continue
            if (bid_side and px >= limit) or ((not bid_side) and px <= limit):
                total += px * sz
        return total

    for bps in (10, 25, 50):
        out[f"bid_depth_{bps}bp_usd"] = depth(bids, bps, True)
        out[f"ask_depth_{bps}bp_usd"] = depth(asks, bps, False)
    bid25 = float(out["bid_depth_25bp_usd"])
    ask25 = float(out["ask_depth_25bp_usd"])
    denom = bid25 + ask25
    imbalance = (bid25 - ask25) / denom if denom > 0 else None
    out["imbalance_25bp"] = imbalance
    out["book_imbalance_25bp_abs"] = abs(imbalance) if imbalance is not None else None
    return out


def parse_meta_ctxs(payload: Any) -> Dict[str, Dict[str, Any]]:
    """Map coin -> asset context from metaAndAssetCtxs."""
    if not (isinstance(payload, list) and len(payload) >= 2):
        return {}
    meta, ctxs = payload[0], payload[1]
    universe = meta.get("universe") if isinstance(meta, dict) else None
    if not isinstance(universe, list) or not isinstance(ctxs, list):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for i, ctx in enumerate(ctxs):
        if i >= len(universe) or not isinstance(ctx, dict):
            continue
        name = universe[i].get("name") if isinstance(universe[i], dict) else None
        if isinstance(name, str):
            out[name] = ctx
    return out


class M6DataCollector:
    """Collect one compact minute snapshot for every coin."""

    def __init__(self, hl_client: Any, bot_db: Path, store: M6Store,
                 coins: Tuple[str, ...] = COINS,
                 now_ms=lambda: int(time.time() * 1000)) -> None:
        self.hl_client = hl_client
        self.bot_db = Path(bot_db)
        self.store = store
        self.coins = tuple(coins)
        self._now_ms = now_ms

    def _record(self, ts_ms: int, endpoint: str, coin: Optional[str], ok: bool,
                bytes_count: int = 0, weight: float = 0.0,
                error: Optional[str] = None) -> None:
        self.store.record_hl_request(
            ts_ms, endpoint, coin, "ok" if ok else "error",
            bytes_count, weight, error=error)

    def _candle_metrics(self, coin: str, ts_ms: int) -> Dict[str, Any]:
        out: Dict[str, Any] = {"candle_close": None, "candle_volume": None,
                                "price_abs_chg_1m_pct": None,
                                "price_abs_chg_5m_pct": None,
                                "volume_5m": None, "candle_age_ms": None}
        if not self.bot_db.exists():
            return out
        try:
            con = sqlite3.connect(f"file:{self.bot_db}?mode=ro", uri=True, timeout=3.0)
            try:
                rows = con.execute(
                    "SELECT timestamp_ms, close, volume FROM candles_1m"
                    " WHERE symbol=? AND timestamp_ms>=? AND timestamp_ms<=?"
                    " ORDER BY timestamp_ms",
                    (coin, int(ts_ms) - 10 * MINUTE_MS, int(ts_ms))).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            return out
        canon = canonical_candle_rows(rows)
        closed = [(int(r[0]), float(r[1]), float(r[2])) for r in canon
                  if int(r[0]) + MINUTE_MS <= int(ts_ms)]
        if not closed:
            return out
        closes = [r[1] for r in closed]
        volumes = [r[2] for r in closed]
        latest_ts = closed[-1][0]
        close = closes[-1]
        out["candle_close"] = close
        out["candle_volume"] = volumes[-1]
        out["candle_age_ms"] = max(0, int(ts_ms) - (latest_ts + MINUTE_MS))
        if len(closes) >= 2 and closes[-2] > 0:
            out["price_abs_chg_1m_pct"] = abs(close / closes[-2] - 1.0) * 100.0
        if len(closes) >= 6 and closes[-6] > 0:
            out["price_abs_chg_5m_pct"] = abs(close / closes[-6] - 1.0) * 100.0
        out["volume_5m"] = sum(volumes[-5:])
        return out

    def _liquidation_metrics(self, coin: str, ts_ms: int) -> Dict[str, Any]:
        out = {"liq_long_5m_usd": None, "liq_short_5m_usd": None,
               "liquidations_5m_usd": None, "liquidation_age_ms": None}
        if not self.bot_db.exists():
            return out
        start = int(ts_ms) - 5 * MINUTE_MS
        try:
            con = sqlite3.connect(f"file:{self.bot_db}?mode=ro", uri=True, timeout=3.0)
            try:
                rows = con.execute(
                    "SELECT side, COALESCE(SUM(notional_usd),0) s FROM liquidation_events"
                    " WHERE symbol=? AND timestamp_ms>? AND timestamp_ms<=?"
                    " GROUP BY side", (coin, start, int(ts_ms))).fetchall()
                latest = con.execute(
                    "SELECT MAX(timestamp_ms) FROM liquidation_events WHERE symbol=?",
                    (coin,)).fetchone()[0]
            finally:
                con.close()
        except sqlite3.Error:
            return out
        sums = {str(side).lower(): float(total or 0.0) for side, total in rows}
        long_usd = sums.get("long", 0.0)
        short_usd = sums.get("short", 0.0)
        out["liq_long_5m_usd"] = long_usd
        out["liq_short_5m_usd"] = short_usd
        out["liquidations_5m_usd"] = long_usd + short_usd
        if latest is not None:
            out["liquidation_age_ms"] = max(0, int(ts_ms) - int(latest))
        return out

    def collect(self, ts_ms: int) -> Dict[str, Dict[str, Any]]:
        """Collect and persist one minute of metrics. Partial public-HL
        failures degrade only the affected fields; candles/liquidations still
        persist because stops and the detector must not depend on the LLM."""
        ts = int(ts_ms)
        meta_payload = None
        meta_bytes = 0
        meta_error: Optional[str] = None
        try:
            meta_payload, meta_bytes = self.hl_client.fetch_meta_and_asset_ctxs()
            self._record(ts, "metaAndAssetCtxs", None, True, meta_bytes, META_WEIGHT)
        except Exception as exc:  # noqa: BLE001 — degrade fields, never kill vigil
            meta_error = type(exc).__name__
            self._record(ts, "metaAndAssetCtxs", None, False, 0, META_WEIGHT, meta_error)
        ctxs = parse_meta_ctxs(meta_payload) if meta_error is None else {}

        out: Dict[str, Dict[str, Any]] = {}
        for coin in self.coins:
            ctx = ctxs.get(coin, {})
            ctx_mid = _float(ctx.get("midPx") or ctx.get("markPx"))
            book_payload: Dict[str, Any] = {}
            book_error: Optional[str] = None
            try:
                book_payload, book_bytes = self.hl_client.fetch_l2_book(coin)
                self._record(ts, "l2Book", coin, True, book_bytes, L2_WEIGHT)
            except Exception as exc:  # noqa: BLE001
                book_error = type(exc).__name__
                self._record(ts, "l2Book", coin, False, 0, L2_WEIGHT, book_error)
            metric = compute_book_metrics(book_payload, fallback_mid=ctx_mid)
            metric["oi"] = _float(ctx.get("openInterest"))
            metric["funding"] = _float(ctx.get("funding"))
            if metric.get("mid") is not None and metric.get("oi") is not None:
                metric["oi_usd"] = float(metric["mid"]) * float(metric["oi"])
            metric.update(self._candle_metrics(coin, ts))
            metric.update(self._liquidation_metrics(coin, ts))
            prev = self.store.metric_at_or_before(coin, ts - 5 * MINUTE_MS,
                                                  tolerance_ms=2 * MINUTE_MS)
            if prev is not None and prev.get("oi") not in (None, 0) and metric.get("oi") is not None:
                metric["oi_abs_chg_5m_pct"] = abs(float(metric["oi"]) / float(prev["oi"]) - 1.0) * 100.0
            else:
                metric["oi_abs_chg_5m_pct"] = None
            metric["book_age_ms"] = 0 if book_error is None else None
            metric["meta_age_ms"] = 0 if meta_error is None else None
            metric["ts_ms"] = ts
            metric["coin"] = coin
            if book_error:
                metric["book_error"] = book_error
            if meta_error:
                metric["meta_error"] = meta_error
            insert_fields = dict(metric)
            insert_fields.pop("ts_ms", None)
            insert_fields.pop("coin", None)
            self.store.insert_metric(ts, coin, **insert_fields)
            out[coin] = metric
        return out


@dataclass
class M6InputResult:
    payload: Dict[str, Any]
    m4_causes: List[str]
    input_hash: str
    uncompressed_bytes: int
    compressed_bytes: int
    data_ts_ms: Optional[int]


def _position_memory(ledger, coin: str, position: Dict[str, Any],
                     mid: Optional[float], now_ms: int) -> Dict[str, Any]:
    entry = float(position["entry_price"])
    qty = float(position["qty"])
    side = str(position["side"])
    unrealized = None
    if mid is not None and mid > 0:
        unrealized = (gross_pnl(side, qty, entry, float(mid))
                      - float(position["entry_fee_usd"])
                      - fee_usd(qty * float(mid))
                      - float(position.get("funding_usd") or 0.0))
    entry_reason = None
    try:
        row = ledger.connect().execute(
            "SELECT detail_json FROM lf_decisions WHERE model='M6' AND symbol=?"
            " AND decision IN ('long','short') AND ts_ms<=? ORDER BY ts_ms DESC LIMIT 1",
            (coin, int(position["entry_ts_ms"]))).fetchone()
        if row is not None and row["detail_json"]:
            detail = json.loads(row["detail_json"])
            entry_reason = detail.get("agent_reason") or detail.get("reason")
    except Exception:
        entry_reason = None
    return {
        "side": side,
        "entry_ts_ms": int(position["entry_ts_ms"]),
        "elapsed_ms": max(0, int(now_ms) - int(position["entry_ts_ms"])),
        "entry_mid": float(position["entry_mid"]),
        "entry_price": entry,
        "current_mid": mid,
        "unrealized_pnl_estimate_usd": unrealized,
        "accrued_funding_usd": float(position.get("funding_usd") or 0.0),
        "entry_reason": entry_reason,
    }


def _recent_trades(ledger, coin: str, limit: int = 5) -> List[Dict[str, Any]]:
    try:
        rows = ledger.connect().execute(
            "SELECT entry_ts_ms,exit_ts_ms,side,entry_price,exit_price,exit_reason,pnl_net_usd"
            " FROM lf_trades WHERE model='M6' AND symbol=?"
            " ORDER BY exit_ts_ms DESC LIMIT ?", (coin, int(limit))).fetchall()
    except sqlite3.Error:
        return []
    return [dict(r) for r in rows]


def _median(values: List[float]) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def price_action_block(bot_db: Path, coin: str, ts_ms: int) -> Dict[str, Any]:
    """Signed price-action block for the agent package (owner audit
    2026-12-23, PR #62 point 1): signed close-to-close changes at 1/5/15/60
    minutes, high/low extremes of the last 60 minutes, the last 30 one-minute
    closes and the 5-minute volume divided by its trailing-24h median.

    Closed candles only — a forming minute never leaks. Positional indexing
    over the closed-candle series, same convention as the collector's
    absolute values the detector uses. Any piece without enough history is
    null, never invented.
    """
    out: Dict[str, Any] = {
        "price_chg_1m_pct": None, "price_chg_5m_pct": None,
        "price_chg_15m_pct": None, "price_chg_60m_pct": None,
        "high_60m": None, "low_60m": None,
        "closes_1m": None, "volume_5m_vs_median_24h": None,
    }
    bot_path = Path(bot_db)
    if not bot_path.exists():
        return out
    try:
        con = sqlite3.connect(f"file:{bot_path}?mode=ro", uri=True, timeout=3.0)
        try:
            rows = con.execute(
                "SELECT timestamp_ms, high, low, close, volume FROM candles_1m"
                " WHERE symbol=? AND timestamp_ms>=? AND timestamp_ms<=?"
                " ORDER BY timestamp_ms",
                (coin, int(ts_ms) - 24 * 3_600_000, int(ts_ms))).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return out
    canon = canonical_candle_rows(rows)
    closed = [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]))
              for r in canon if int(r[0]) + MINUTE_MS <= int(ts_ms)]
    if not closed:
        return out
    closes = [r[3] for r in closed]
    volumes = [r[4] for r in closed]
    for minutes, key in ((1, "price_chg_1m_pct"), (5, "price_chg_5m_pct"),
                         (15, "price_chg_15m_pct"), (60, "price_chg_60m_pct")):
        if len(closes) > minutes and closes[-1 - minutes] > 0:
            out[key] = (closes[-1] / closes[-1 - minutes] - 1.0) * 100.0
    window60 = closed[-60:]
    out["high_60m"] = max(r[1] for r in window60)
    out["low_60m"] = min(r[2] for r in window60)
    out["closes_1m"] = closes[-30:]
    rolling = [sum(volumes[i - 4:i + 1]) for i in range(4, len(volumes))]
    median_5m = _median(rolling)
    if median_5m is not None and median_5m > 0 and len(volumes) >= 5:
        out["volume_5m_vs_median_24h"] = sum(volumes[-5:]) / median_5m
    return out


def _parse_iso_ms(text: Any) -> Optional[int]:
    """Parse the API's UTC ISO strings ("2026-12-23T15:14:12Z") to epoch ms."""
    if not isinstance(text, str) or not text.strip():
        return None
    value = text.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        from datetime import datetime, timezone
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def lf_context_block(store: M6Store, now_ms: int, coins: Tuple[str, ...],
                     event_context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The five LF context sources for the v3 package (spec Emenda 2).

    news / catalysts / context come from the scheduled-collection extracts
    in the store — always the newest snapshot at or before the decision
    instant, with age and staleness marked, never hidden. News rows the site
    had not yet seen at the decision instant are filtered out. Catalyst rows
    carry ``minutes_until`` against the decision instant. flow / hl_stops
    exist only on event decisions and come from the fresh parallel fetch,
    already extracted. Missing sources are null — never invented.
    """
    now = int(now_ms)
    block: Dict[str, Any] = {"news": None, "catalysts": None,
                             "context": {}, "flow": None, "hl_stops": None}

    news_row = store.latest_lf_context("news", "", now)
    news_view = source_view(news_row, now, NEWS_STALE_MS)
    if news_view is not None:
        rows = (news_view.get("data") or {}).get("rows") or []
        kept: List[Dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            seen_ms = _parse_iso_ms(row.get("first_seen"))
            if seen_ms is not None and seen_ms > now:
                continue  # the site had not seen this yet at the decision
            kept.append(row)
        block["news"] = {
            "collected_ts_ms": news_view["collected_ts_ms"],
            "age_ms": news_view["age_ms"],
            "stale": news_view["stale"],
            "rows": kept,
        }

    cat_row = store.latest_lf_context("catalysts", "", now)
    cat_view = source_view(cat_row, now, CATALYSTS_STALE_MS)
    if cat_view is not None:
        rows = []
        for row in (cat_view.get("data") or {}).get("rows") or []:
            if not isinstance(row, dict):
                continue
            out_row = dict(row)
            t_ms = _parse_iso_ms(row.get("t"))
            out_row["minutes_until"] = (round((t_ms - now) / 60000.0, 2)
                                        if t_ms is not None else None)
            rows.append(out_row)
        block["catalysts"] = {
            "collected_ts_ms": cat_view["collected_ts_ms"],
            "age_ms": cat_view["age_ms"],
            "stale": cat_view["stale"],
            "rows": rows,
        }

    for coin in coins:
        row = store.latest_lf_context("context", coin, now)
        view = source_view(row, now, CONTEXT_STALE_MS)
        if view is None:
            block["context"][coin] = None
        else:
            # flattened uniform shape: age markers plus the extract content
            merged = {"collected_ts_ms": view["collected_ts_ms"],
                      "age_ms": view["age_ms"], "stale": view["stale"]}
            data = view.get("data") or {}
            if isinstance(data, dict):
                merged.update(data)
            block["context"][coin] = merged

    if event_context:
        for source in ("flow", "hl_stops"):
            item = event_context.get(source)
            if not isinstance(item, dict):
                continue
            if "data" in item and isinstance(item["data"], dict):
                out = dict(item["data"])
                if item.get("as_of"):
                    out["as_of"] = item["as_of"]
                block[source] = out
            elif item.get("missing"):
                block[source] = {"missing": str(item["missing"])}
    return cap_lf_context(block)


def assemble_m6_input(store: M6Store, ledger, recorder_db: Path,
                      ts_ms: int, *, kind: str,
                      event: Optional[Dict[str, Any]],
                      bot_db: Path,
                      event_context: Optional[Dict[str, Any]] = None,
                      coins: Tuple[str, ...] = COINS) -> M6InputResult:
    """Assemble the canonical M6 package at decision instant ``ts_ms``."""
    now = int(ts_ms)
    try:
        m4 = assemble_agent_input(Path(recorder_db), now, coins)
        m4_payload = m4.payload
        m4_causes = list(m4.causes)
    except Exception as exc:  # recorder absent/corrupt — omit, never invent
        m4_payload = {"coins": {}}
        m4_causes = [f"input_unavailable:{type(exc).__name__}"]
    metrics = store.latest_metrics(coins, now)
    data_ts_values = [int(m["ts_ms"]) for m in metrics.values() if m.get("ts_ms") is not None]
    data_ts = max(data_ts_values) if data_ts_values else None
    coin_out: Dict[str, Any] = {}
    for coin in coins:
        metric = metrics.get(coin)
        if metric is None:
            market = {"missing": "no_metric_row"}
            mid = None
        else:
            mid = metric.get("mid")
            market = {
                "asof_ts_ms": int(metric["ts_ms"]),
                "age_ms": max(0, now - int(metric["ts_ms"])),
                "mid": metric.get("mid"),
                "spread_bps": metric.get("spread_bps"),
                "depth_within_bp": {
                    "10": {"bid_usd": metric.get("bid_depth_10bp_usd"),
                            "ask_usd": metric.get("ask_depth_10bp_usd")},
                    "25": {"bid_usd": metric.get("bid_depth_25bp_usd"),
                            "ask_usd": metric.get("ask_depth_25bp_usd")},
                    "50": {"bid_usd": metric.get("bid_depth_50bp_usd"),
                            "ask_usd": metric.get("ask_depth_50bp_usd")},
                },
                "imbalance_25bp": metric.get("imbalance_25bp"),
                "oi": metric.get("oi"),
                "funding": metric.get("funding"),
                "candle_close": metric.get("candle_close"),
                "candle_volume": metric.get("candle_volume"),
                "price_abs_chg_1m_pct": metric.get("price_abs_chg_1m_pct"),
                "price_abs_chg_5m_pct": metric.get("price_abs_chg_5m_pct"),
                "volume_5m": metric.get("volume_5m"),
                "liq_long_5m_usd": metric.get("liq_long_5m_usd"),
                "liq_short_5m_usd": metric.get("liq_short_5m_usd"),
                "liquidations_5m_usd": metric.get("liquidations_5m_usd"),
                "oi_abs_chg_5m_pct": metric.get("oi_abs_chg_5m_pct"),
                "book_age_ms": metric.get("book_age_ms"),
                "meta_age_ms": metric.get("meta_age_ms"),
                "candle_age_ms": metric.get("candle_age_ms"),
                "liquidation_age_ms": metric.get("liquidation_age_ms"),
            }
            # signed 5-minute open-interest change from the minute metric rows
            oi_now = metric.get("oi")
            prev = store.metric_at_or_before(
                coin, int(metric["ts_ms"]) - 5 * MINUTE_MS)
            oi_prev = prev.get("oi") if prev is not None else None
            if oi_now is not None and oi_prev is not None and float(oi_prev) > 0:
                market["oi_chg_5m_pct"] = (float(oi_now) / float(oi_prev) - 1.0) * 100.0
            else:
                market["oi_chg_5m_pct"] = None
        # candle-derived price action is independent of the metric row —
        # candles and HL metrics fail differently
        market.update(price_action_block(bot_db, coin, now))
        market.setdefault("oi_chg_5m_pct", None)
        pos = ledger.get_open_position("M6", coin)
        memory = store.memory_get(coin)
        coin_out[coin] = {
            "market": market,
            "memory": {
                "watching_for": memory.get("watching_for"),
                "invalidation": memory.get("invalidation"),
                "watching_age_ms": (max(0, now - int(memory["updated_ts_ms"]))
                                     if memory.get("updated_ts_ms") is not None else None),
                "position": (_position_memory(ledger, coin, pos, mid, now)
                              if pos is not None else None),
                "last_decisions": store.decisions_for_coin(coin, 6),
                "last_trades": _recent_trades(ledger, coin, 5),
            },
            "m4_fragments": (m4_payload.get("coins") or {}).get(coin, {}),
        }
    event_payload = None
    if event is not None:
        try:
            event_metrics = json.loads(event.get("metrics_json") or "{}")
        except Exception:
            event_metrics = {}
        try:
            event_percentiles = json.loads(event.get("percentiles_json") or "{}")
        except Exception:
            event_percentiles = {}
        event_payload = {
            "id": int(event["id"]), "ts_ms": int(event["ts_ms"]),
            "coin": event["coin"], "cause": event["cause"],
            "age_ms": max(0, now - int(event["ts_ms"])),
            "metrics": event_metrics,
            "percentiles": event_percentiles,
        }
    lf_block = lf_context_block(store, now, coins,
                                event_context if kind == "event" else None)
    payload: Dict[str, Any] = {
        "input_version": INPUT_VERSION,
        "ts_ms": now,
        "kind": kind,
        "event": event_payload,
        "data_ts_ms": data_ts,
        "coins": coin_out,
        "m4_input_version": m4_payload.get("input_version"),
        "news": lf_block.get("news"),
        "catalysts": lf_block.get("catalysts"),
        "context": lf_block.get("context"),
        "flow": lf_block.get("flow"),
        "hl_stops": lf_block.get("hl_stops"),
    }
    if lf_block.get("trimmed"):
        payload["lf_context_trimmed"] = lf_block["trimmed"]
    if m4_causes:
        payload["m4_data_causes"] = sorted(m4_causes)
    text = canonical_json(payload)
    return M6InputResult(
        payload=payload,
        m4_causes=sorted(m4_causes),
        input_hash=sha256_text(text),
        uncompressed_bytes=len(text.encode("utf-8")),
        compressed_bytes=len(zlib.compress(text.encode("utf-8"))),
        data_ts_ms=data_ts,
    )
