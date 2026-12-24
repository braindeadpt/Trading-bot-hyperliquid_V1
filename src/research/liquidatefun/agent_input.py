"""Fixed M4 input package ``lf_agent_input_v1`` — extraction and assembly.

The package is deliberately narrow: the frozen prereg §M4 allows only the
fields documented in ``docs/LIQUIDATEFUN_FIELDS.md``. The recorder extracts
compact per-endpoint fragments from responses it already collects (zero extra
Liquidate.Fun calls); the agent assembles one canonical package from the
freshest recorder rows at the 15-minute decision grid.

Look-ahead/freshness contract (prereg §2 plus Emenda 1 — 2026-12-19):
- only rows whose ``meta.as_of`` exists and is ``<= t`` enter a package;
- snapshot age at decision time <= 15 min;
- hl_orders age at decision time <= 30 min;
- M4 carry rows are usable within 70 min of their hourly collection
  (measured from ``ts_fetch_ms``); M3 separately keeps the frozen 10-minute
  rule in the paper daemon;
- rows with ``ok=0`` (including meta alerts or missing essential fields) never
  enter the package.

The module is stdlib-only and performs no network IO.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .models import (
    COINS,
    FRESHNESS_CARRY_AGENT_MS,
    FRESHNESS_HL_ORDERS_MS,
    FRESHNESS_SNAPSHOT_MS,
)

INPUT_VERSION = "lf_agent_input_v1"
MAX_WALLS = 10
MAX_LIQUIDATION_BAND_PCT = 5.0


def canonical_json(payload: Dict[str, Any]) -> str:
    """Canonical compact JSON — stable hash input and token-efficient."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def payload_hash(payload: Dict[str, Any]) -> str:
    return sha256_text(canonical_json(payload))


def compressed_size(payload: Dict[str, Any]) -> int:
    return len(zlib.compress(canonical_json(payload).encode("utf-8")))


def uncompressed_size(payload: Dict[str, Any]) -> int:
    return len(canonical_json(payload).encode("utf-8"))


def projected_daily_bytes(snapshot_fragment_bytes: int,
                          hl_orders_fragment_bytes: int,
                          carry_fragment_bytes: int,
                          decision_payload_compressed_bytes: int = 0) -> Dict[str, int]:
    """Projected recorder/agent storage for the fixed cadence.

    432 snapshots + 288 hl_orders + 72 carry rows/day, plus 96 compressed
    decision input payloads if the agent writes one per 15-min cycle. This
    is the measurement relevant to the <=20 MB/day storage budget; it is not
    an API-call estimate.
    """
    snapshot_total = int(snapshot_fragment_bytes) * 432
    orders_total = int(hl_orders_fragment_bytes) * 288
    carry_total = int(carry_fragment_bytes) * 72
    decisions_total = int(decision_payload_compressed_bytes) * 96
    return {
        "snapshot": snapshot_total,
        "hl_orders": orders_total,
        "carry": carry_total,
        "decision_payloads": decisions_total,
        "total": snapshot_total + orders_total + carry_total + decisions_total,
    }


# ---------------------------------------------------------------------------
# Compact fragment extraction — only fields mapped in docs/LIQUIDATEFUN_FIELDS.md
# ---------------------------------------------------------------------------

def _obj(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _clean_number_keys(src: Dict[str, Any], keys: Iterable[str]) -> Dict[str, Any]:
    return {k: src.get(k) for k in keys}


def extract_snapshot_agent_fragment(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Compact snapshot fragment for M4, mapped 1:1 to the real probe fields."""
    p = payload if isinstance(payload, dict) else {}
    price = _obj(p.get("price"))
    liq = _obj(p.get("liquidations"))
    liq_1h = _obj(liq.get("1h"))
    liq_24h = _obj(liq.get("24h"))
    flow = _obj(p.get("flow"))
    flow_5m = _obj(flow.get("5m"))
    flow_1h = _obj(flow.get("1h"))
    oi = _obj(p.get("open_interest"))
    depth = _obj(p.get("depth_within_50bp"))
    options = _obj(p.get("options"))
    liqmap = _obj(p.get("liquidation_map"))

    oi_venues = [
        _clean_number_keys(v, ("venue", "usd", "chg_1h"))
        for v in _list(oi.get("venues")) if isinstance(v, dict)
    ]
    depth_venues = [
        _clean_number_keys(v, ("venue", "bid_usd", "ask_usd"))
        for v in _list(depth.get("venues")) if isinstance(v, dict)
    ]
    wall_rows = sorted(
        (w for w in _list(p.get("walls")) if isinstance(w, dict)),
        key=lambda w: float(w.get("usd") or 0.0), reverse=True)
    walls = [
        _clean_number_keys(w, ("side", "price", "dist_bps", "usd", "venue", "market"))
        for w in wall_rows[:MAX_WALLS]
    ]
    bands = [
        _clean_number_keys(b, ("band_pct", "shorts_above_usd", "longs_below_usd", "tilt", "site", "thin"))
        for b in _list(liqmap.get("bands"))
        if isinstance(b, dict)
        and isinstance(b.get("band_pct"), (int, float))
        and float(b.get("band_pct")) <= MAX_LIQUIDATION_BAND_PCT
    ]
    spans = [
        _clean_number_keys(s, ("over", "hours", "median_pct", "p90_pct", "band_pct", "cases"))
        for s in _list(_obj(liqmap.get("moves")).get("spans")) if isinstance(s, dict)
    ]

    def cluster(name: str) -> Any:
        c = liqmap.get(name)
        if c is None:
            return None
        if not isinstance(c, dict):
            return c
        return _clean_number_keys(c, (
            "price", "low", "high", "side", "dist_pct", "in_range_usd",
            "site_label_usd", "cluster", "swept", "lookback", "crossed_days",
            "cover", "resting_usd"))

    return {
        "price": _clean_number_keys(price, ("last", "at", "chg_1h", "chg_24h", "low_24h", "high_24h")),
        "liquidations": {
            "1h": _clean_number_keys(liq_1h, ("long_usd", "long_n", "short_usd", "short_n", "largest_usd")),
            "24h": _clean_number_keys(liq_24h, ("long_usd", "long_n", "short_usd", "short_n", "largest_usd")),
        },
        "taker_flow": {
            "5m": _clean_number_keys(flow_5m, ("perp_buy_usd", "perp_sell_usd", "perp_net_usd", "perp_buy_share", "spot_net_usd", "coinbase_premium_bps")),
            "1h": _clean_number_keys(flow_1h, ("perp_buy_usd", "perp_sell_usd", "perp_net_usd", "perp_buy_share", "spot_net_usd", "coinbase_premium_bps")),
        },
        "open_interest": {
            "all_exchanges_usd": oi.get("all_exchanges_usd"),
            "all_exchanges_at": oi.get("all_exchanges_at"),
            "chg_1h": oi.get("chg_1h"),
            "chg_24h": oi.get("chg_24h"),
            "direct_exchanges_usd": oi.get("direct_exchanges_usd"),
            "direct_chg_1h": oi.get("direct_chg_1h"),
            "direct_chg_24h": oi.get("direct_chg_24h"),
            "venues": oi_venues,
        },
        "funding_pct": p.get("funding_pct"),
        "accounts_long_pct": p.get("accounts_long_pct"),
        "depth_within_50bp": {
            "bid_usd": depth.get("bid_usd"),
            "ask_usd": depth.get("ask_usd"),
            "venues": depth_venues,
            "not_counted": list(depth.get("not_counted") or []),
        },
        "walls": walls,
        "options": _clean_number_keys(options, (
            "dvol", "front_atm_iv", "gamma_flip", "max_pain_front",
            "front_expiry", "max_pain_week", "week_expiry")),
        "liquidation_map": {
            "band_pct": liqmap.get("band_pct"),
            "shorts_above_usd": liqmap.get("shorts_above_usd"),
            "longs_below_usd": liqmap.get("longs_below_usd"),
            "bands": bands,
            "cluster_above": cluster("cluster_above"),
            "cluster_below": cluster("cluster_below"),
            "level_above": liqmap.get("level_above"),
            "level_below": liqmap.get("level_below"),
            "moves_spans": spans,
        },
    }


def extract_hl_orders_agent_fragment(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Compact ±1% hl_orders summary — aggregate forced flow plus per-map totals."""
    p = payload if isinstance(payload, dict) else {}
    ffb = _obj(p.get("forced_flow_within_band"))
    large = _obj(p.get("large_triggers"))
    maps = []
    for m in _list(p.get("maps")):
        if not isinstance(m, dict):
            continue
        maps.append(_clean_number_keys(m, (
            "kind", "side", "intent", "orders", "wallets", "usd",
            "within_band_usd", "orders_within_band")))
    return {
        "band_pct": p.get("band_pct"),
        "ref_price": p.get("ref_price"),
        "snapshot": p.get("snapshot"),
        "forced_flow_within_band": _clean_number_keys(ffb, (
            "buy_triggers_usd", "sell_triggers_usd", "resting_bids_usd", "resting_asks_usd")),
        "large_triggers": _clean_number_keys(large, (
            "standing", "standing_usd", "placed_last_hour", "gone_last_hour")),
        "maps": maps,
    }


def extract_carry_agent_fragment(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Cross-venue funding fragment; all venue rates are part of the fixed input."""
    p = payload if isinstance(payload, dict) else {}
    coins = _list(p.get("coins"))
    summary = coins[0] if coins and isinstance(coins[0], dict) else {}
    exchanges = [
        _clean_number_keys(e, ("exchange", "t", "rate_8h_pct", "rate_pct", "interval_h", "next_funding"))
        for e in _list(p.get("exchanges")) if isinstance(e, dict)
    ]
    return {
        "summary": _clean_number_keys(summary, (
            "coin", "exchanges", "highest", "lowest", "gap_8h_pct",
            "gap_a_year_pct", "median_8h_pct")),
        "exchanges": exchanges,
    }


# ---------------------------------------------------------------------------
# Assembly from recorder.db rows
# ---------------------------------------------------------------------------

def _parse_iso_ms(text: Any) -> Optional[int]:
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        t = text.strip()
        if t.endswith("Z"):
            t = t[:-1] + "+00:00"
        parsed = datetime.fromisoformat(t)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)
    except Exception:
        return None


def _get_path(payload: Dict[str, Any], path: str) -> Any:
    cur: Any = payload
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


# Key paths that must exist in every valid M4 package. Optional-by-design
# nulls (liquidation levels) are intentionally absent from this list; keys
# whose legitimate value may be an empty list (walls) are validated by type.
SNAPSHOT_REQUIRED_PATHS = (
    "price.last", "price.chg_1h", "price.chg_24h",
    "liquidations.1h.long_usd", "liquidations.1h.short_usd",
    "liquidations.24h.long_usd", "liquidations.24h.short_usd",
    "taker_flow.5m.perp_net_usd", "taker_flow.5m.spot_net_usd",
    "taker_flow.5m.coinbase_premium_bps",
    "taker_flow.1h.perp_net_usd", "taker_flow.1h.spot_net_usd",
    "taker_flow.1h.coinbase_premium_bps",
    "open_interest.all_exchanges_usd", "open_interest.chg_1h",
    "open_interest.chg_24h", "funding_pct", "accounts_long_pct",
    "depth_within_50bp.bid_usd", "depth_within_50bp.ask_usd",
    "liquidation_map.shorts_above_usd", "liquidation_map.longs_below_usd",
)
HL_ORDERS_REQUIRED_PATHS = (
    "band_pct", "ref_price",
    "forced_flow_within_band.buy_triggers_usd",
    "forced_flow_within_band.sell_triggers_usd",
    "forced_flow_within_band.resting_bids_usd",
    "forced_flow_within_band.resting_asks_usd",
)
CARRY_REQUIRED_PATHS = ("exchanges",)


def validate_fragment(kind: str, fragment: Dict[str, Any]) -> List[str]:
    """Machine-readable missing/degraded field causes for one fragment."""
    causes: List[str] = []
    if kind == "snapshot":
        required = SNAPSHOT_REQUIRED_PATHS
    elif kind == "hl_orders":
        required = HL_ORDERS_REQUIRED_PATHS
    else:
        required = CARRY_REQUIRED_PATHS
    for path in required:
        if _get_path(fragment, path) is None:
            causes.append(f"missing_{kind}_{path}")
    if kind == "snapshot":
        if not isinstance(fragment.get("options"), dict):
            causes.append("missing_snapshot_options")
        if not isinstance(fragment.get("walls"), list):
            causes.append("missing_snapshot_walls")
        if not isinstance(_get_path(fragment, "open_interest.venues"), list):
            causes.append("missing_snapshot_open_interest_venues")
        if not isinstance(_get_path(fragment, "liquidation_map.bands"), list):
            causes.append("missing_snapshot_liquidation_map_bands")
    if kind == "carry" and not fragment.get("exchanges"):
        causes.append("missing_carry_exchanges")
    return causes


@dataclass
class AgentInputResult:
    payload: Dict[str, Any]
    causes: List[str]
    input_hash: str
    uncompressed_bytes: int
    compressed_bytes: int


def _ro_connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    return con


def kind_table_name(table: str) -> str:
    return table.replace("_cycles", "")


def _latest_fragment_row(con: sqlite3.Connection, table: str, coin: str,
                         t_ms: int) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    kind = kind_table_name(table)
    try:
        row = con.execute(
            f"SELECT ts_fetch_ms, as_of, alerts_json, agent_json FROM {table}"
            " WHERE coin=? AND ok=1 AND ts_fetch_ms<=?"
            " ORDER BY ts_fetch_ms DESC LIMIT 1", (coin, t_ms)).fetchone()
    except sqlite3.Error:
        return None, f"no_{kind}_row"
    if row is None:
        return None, f"no_{kind}_row"
    if not row["agent_json"]:
        return None, f"missing_{kind}_agent_fragment"
    try:
        fragment = json.loads(row["agent_json"])
    except Exception:
        return None, f"invalid_{kind}_agent_fragment"
    try:
        alerts = json.loads(row["alerts_json"] or "[]")
    except Exception:
        alerts = ["unparseable_alerts_json"]
    return {
        "ts_fetch_ms": int(row["ts_fetch_ms"]),
        "as_of": row["as_of"],
        "alerts": alerts if isinstance(alerts, list) else [alerts],
        "fragment": fragment,
    }, None


def assemble_agent_input(recorder_db: Path, t_ms: int,
                         coins: Tuple[str, ...] = COINS) -> AgentInputResult:
    """Assemble the fixed three-coin input package at decision instant ``t``.

    The result always carries a payload — possibly partial — so the decision
    row can archive exactly what was available. Any cause means degraded
    input and the agent must write ``not_decided`` without calling Marin.
    """
    causes: List[str] = []
    out_coins: Dict[str, Any] = {}
    con = _ro_connect(Path(recorder_db))
    try:
        for coin in coins:
            coin_out: Dict[str, Any] = {}
            for kind, table, freshness_ms, freshness_basis in (
                ("snapshot", "snapshot_cycles", FRESHNESS_SNAPSHOT_MS, "as_of"),
                ("hl_orders", "hl_orders_cycles", FRESHNESS_HL_ORDERS_MS, "as_of"),
                ("carry", "carry_cycles", FRESHNESS_CARRY_AGENT_MS, "collection"),
            ):
                row, cause = _latest_fragment_row(con, table, coin, t_ms)
                if cause:
                    causes.append(f"{coin}:{cause}")
                    continue
                assert row is not None
                as_of_ms = _parse_iso_ms(row["as_of"])
                if as_of_ms is None:
                    causes.append(f"{coin}:missing_{kind}_as_of")
                    continue
                if as_of_ms > t_ms:
                    causes.append(f"{coin}:lookahead_{kind}")
                    continue
                if row["alerts"]:
                    causes.append(f"{coin}:meta_alerts_{kind}")
                    continue
                if freshness_basis == "collection":
                    age_ms = max(0, t_ms - int(row["ts_fetch_ms"]))
                else:
                    age_ms = max(0, t_ms - as_of_ms)
                if age_ms > freshness_ms:
                    causes.append(f"{coin}:stale_{kind}")
                    continue
                fragment_causes = validate_fragment(kind, row["fragment"])
                causes.extend(f"{coin}:{c}" for c in fragment_causes)
                coin_out[kind] = {
                    "meta": {"as_of": row["as_of"], "alerts": row["alerts"]},
                    "age_ms_at_decision": age_ms,
                    **row["fragment"],
                }
            out_coins[coin] = coin_out
    finally:
        con.close()

    payload: Dict[str, Any] = {
        "input_version": INPUT_VERSION,
        "ts_ms": int(t_ms),
        "coins": out_coins,
        "freshness_limits_ms": {
            "snapshot": FRESHNESS_SNAPSHOT_MS,
            "hl_orders": FRESHNESS_HL_ORDERS_MS,
            "carry_since_collection": FRESHNESS_CARRY_AGENT_MS,
        },
    }
    if causes:
        payload["degraded_causes"] = sorted(causes)
    text = canonical_json(payload)
    return AgentInputResult(
        payload=payload,
        causes=sorted(causes),
        input_hash=sha256_text(text),
        uncompressed_bytes=len(text.encode("utf-8")),
        compressed_bytes=len(zlib.compress(text.encode("utf-8"))),
    )
