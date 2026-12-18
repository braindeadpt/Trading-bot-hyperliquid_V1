"""Liquidate.Fun experiment signals S1/S2/S3 — pure functions, no IO.

Frozen prereg (notes/liquidatefun-experiment-prereg-2026-11-27.md):

- ``S1 = (buy_triggers_usd - sell_triggers_usd) / hl_open_interest_usd``
  — resting-order imbalance inside the ±1% band, normalized by the coin's
  Hyperliquid open interest. Fields: ``forced_flow_within_band`` of
  /v1/hl_orders (plural names, see docs/LIQUIDATEFUN_FIELDS.md) over
  ``snapshot.open_interest.venues[Hyperliquid].usd``.
- ``S2 = (long_liquidations_1h_usd - short_liquidations_1h_usd) /
  total_open_interest_usd`` — liquidation imbalance over the aggregated OI.
- ``S3 = funding_hl_8h - mediana(funding_outras_venues_8h)`` — HL 8h-normalized
  funding minus the median of the OTHER venues, excluding HL itself and
  excluding venues whose rate is null. The exclusion list is part of the
  output because a degraded venue set changes the meaning of the number.

These are diagnostics only in Phase 2 — nothing here is a trade decision.
Every function is total: degenerate inputs (None, zero denominators,
empty venue sets) yield None, never exceptions.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median
from typing import Any, Dict, List, Optional, Tuple


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def s1_order_imbalance(buy_triggers_usd: Any, sell_triggers_usd: Any,
                       oi_hl_usd: Any) -> Optional[float]:
    """S1 — (buy − sell triggers inside ±1%) / HL open interest."""
    buy = _num(buy_triggers_usd)
    sell = _num(sell_triggers_usd)
    oi = _num(oi_hl_usd)
    if buy is None or sell is None or oi is None or oi <= 0:
        return None
    return (buy - sell) / oi


def s2_liquidation_imbalance(long_liq_1h_usd: Any, short_liq_1h_usd: Any,
                             oi_all_usd: Any) -> Optional[float]:
    """S2 — (long − short liquidations 1h) / aggregated open interest."""
    longs = _num(long_liq_1h_usd)
    shorts = _num(short_liq_1h_usd)
    oi = _num(oi_all_usd)
    if longs is None or shorts is None or oi is None or oi <= 0:
        return None
    return (longs - shorts) / oi


@dataclass(frozen=True)
class S3Result:
    """S3 plus its provenance — the exclusion list is data, not noise."""
    value: Optional[float]
    hl_rate_8h_pct: Optional[float]
    median_others_8h_pct: Optional[float]
    n_venues: int
    n_in_median: int
    excluded: Tuple[str, ...] = field(default_factory=tuple)


def s3_funding_dispersion(exchanges: Any) -> S3Result:
    """S3 from the carry payload's ``exchanges`` list.

    Uses ``rate_8h_pct`` exclusively — the API's cross-venue normalized
    scale (HL itself is natively hourly, never multiply again). Venues
    with a null/non-numeric rate are excluded from the median and named
    in ``excluded``; HL is never part of the median even when present.
    """
    if not isinstance(exchanges, list):
        return S3Result(None, None, None, 0, 0)
    hl_rate: Optional[float] = None
    others: List[float] = []
    excluded: List[str] = []
    for entry in exchanges:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("exchange") or "?")
        rate = _num(entry.get("rate_8h_pct"))
        if name == "Hyperliquid":
            hl_rate = rate  # even if null — recorded, never in the median
            continue
        if rate is None:
            excluded.append(name)
        else:
            others.append(rate)
    med = median(others) if others else None
    value = (hl_rate - med) if (hl_rate is not None and med is not None) else None
    return S3Result(value=value, hl_rate_8h_pct=hl_rate,
                    median_others_8h_pct=med, n_venues=len(exchanges),
                    n_in_median=len(others), excluded=tuple(sorted(excluded)))


# ---------------------------------------------------------------------------
# Extraction helpers — pull exactly the persisted fields from raw payloads
# ---------------------------------------------------------------------------

def extract_snapshot_fields(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The M1/M2 fields of one /v1/snapshot payload (docs/LIQUIDATEFUN_FIELDS.md).

    Missing sections yield None fields — the recorder stores them as NULL
    and the consumer treats the cycle as degraded, never invented zeros.
    """
    out: Dict[str, Any] = {
        "price_last": None, "long_liq_1h_usd": None, "short_liq_1h_usd": None,
        "oi_all_usd": None, "oi_hl_usd": None, "funding_pct": None,
        "accounts_long_pct": None, "depth_bid_usd": None, "depth_ask_usd": None,
    }
    if not isinstance(payload, dict):
        return out
    price = payload.get("price")
    if isinstance(price, dict):
        out["price_last"] = _num(price.get("last"))
    liq = payload.get("liquidations")
    if isinstance(liq, dict):
        h1 = liq.get("1h")
        if isinstance(h1, dict):
            out["long_liq_1h_usd"] = _num(h1.get("long_usd"))
            out["short_liq_1h_usd"] = _num(h1.get("short_usd"))
    oi = payload.get("open_interest")
    if isinstance(oi, dict):
        out["oi_all_usd"] = _num(oi.get("all_exchanges_usd"))
        venues = oi.get("venues")
        if isinstance(venues, list):
            for v in venues:
                if isinstance(v, dict) and v.get("venue") == "Hyperliquid":
                    out["oi_hl_usd"] = _num(v.get("usd"))
                    break
    out["funding_pct"] = _num(payload.get("funding_pct"))
    out["accounts_long_pct"] = _num(payload.get("accounts_long_pct"))
    depth = payload.get("depth_within_50bp")
    if isinstance(depth, dict):
        out["depth_bid_usd"] = _num(depth.get("bid_usd"))
        out["depth_ask_usd"] = _num(depth.get("ask_usd"))
    return out


def extract_hl_orders_fields(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The M1 fields of one /v1/hl_orders payload (plural trigger names)."""
    out: Dict[str, Any] = {
        "ref_price": None, "band_pct": None, "buy_triggers_usd": None,
        "sell_triggers_usd": None, "resting_bids_usd": None,
        "resting_asks_usd": None,
    }
    if not isinstance(payload, dict):
        return out
    out["ref_price"] = _num(payload.get("ref_price"))
    out["band_pct"] = _num(payload.get("band_pct"))
    ffb = payload.get("forced_flow_within_band")
    if isinstance(ffb, dict):
        out["buy_triggers_usd"] = _num(ffb.get("buy_triggers_usd"))
        out["sell_triggers_usd"] = _num(ffb.get("sell_triggers_usd"))
        out["resting_bids_usd"] = _num(ffb.get("resting_bids_usd"))
        out["resting_asks_usd"] = _num(ffb.get("resting_asks_usd"))
    return out
