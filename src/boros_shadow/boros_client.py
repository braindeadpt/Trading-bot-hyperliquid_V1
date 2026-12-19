"""Boros markets fetcher + universe parsing (prereg §Phase-1.1).

Source: GET https://api-boros.pendle.finance/apis/v1/markets — migrated
2026-12-19 (forward amendment at the end of PREREGISTER_BOROS_SPREAD.md)
after Pendle retired the legacy host api.boros.finance ~2026-12-03.
Transport differences vs the legacy open-api, all handled here:
- envelope is {"results": [...], "resumeToken": t, "syncStatus": {...}}
  — cursor-paginated (base64 {"lastMarketId": N}), no skip/total
- no top-level `state` string; config.status numeric enum per the
  OpenAPI spec: 0=PAUSED, 1=CLOSE_ONLY, 2=GOOD, 3=ALO. Owner-adjudicated
  mapping (amendment item 3): 2 is the legacy "Normal"; every other
  value maps to a non-"Normal" string, exactly like any legacy
  state != "Normal" — no new rules
- metadata.platformName/assetSymbol are gone; replacements are
  platform.name (row level) and metadata.underlyingSymbol
  (amendment item 1). Legacy rows (stored snapshots replayed by the
  backfill) still carry the old keys — both shapes parse
- matured markets keep config.status=2 but DROP data.bestBid/bestAsk;
  an absent quote is None here, never 0.0 — a missing price is never
  invented (amendment item 4)

Legacy shapes verified 2026-10-15 (pre-migration):
- imData.name e.g. "Hyperliquid BTC 30 Oct 2026",
  "Binance ETHUSDT 30 Oct 2026",
  "Hyperliquid ETH - Gate ETHUSDT 27 Nov 2026" (spread)
- imData.maturity is unix seconds
- data.bestBid/bestAsk/floatingApr are decimal APR (0.075 = 7.5%/yr)
- config.takerFee / extConfig.settleFeeRate are scaled by 1e18

Spread markets (launched 2026-10-15; live example marketId 232,
fetched 2026-10-19 — verbatim fields):
  imData.name    "Hyperliquid ETH - Gate ETHUSDT 27 Nov 2026"
  imData.symbol  "HYPERLIQUID-ETH-GATE-ETHUSDT-27NOV2026"
  imData.maturity 1795737600
  metadata.assetSymbol   "ETH"
  metadata.platformName  "HL-GATE"     (sign: HL leg - B leg)
  metadata.isSpreadMarket true
  extConfig.paymentPeriod 28800        (8h settlements, vs 3600 on YU)
  extConfig.settleFeeRate  "2000000000000000"  (0.2%/yr)
  config.takerFee        "1000000000000000"    (0.1%/yr)
  data.bestBid/bestAsk   0.0335/0.0345 (the tradeable fixed spread)
  data.floatingApr       0.02847       (realized HL - Gate differential)
  state "Normal"
"""
from __future__ import annotations

import hashlib
import json
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from src.boros_shadow import spec

HTTP_TIMEOUT_S = 20
_UA = {"User-Agent": "boros-shadow-research",
       "Content-Type": "application/json"}   # HL info POST needs JSON CT


def fetch_json(url: str, body: Optional[bytes] = None) -> Any:
    # audit-ok: AUDIT-003 — public read-only market data, see SECURITY.md §2.4
    req = urllib.request.Request(url, data=body, headers=_UA)
    # audit-ok: AUDIT-003 — declared prereg endpoints; module-constant URLs
    return json.loads(urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S)
                      .read().decode())


def sha256_payload(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest()


# Runaway-cursor guard: a misbehaving API re-issuing the same token
# forever must not turn the minutely loop into a hammer. 100 pages x
# 100 rows is 10x the live universe (~268) — transport safety, not a
# trading rule.
MAX_PAGES = 100


def fetch_boros_markets(fetch_fn=None) -> List[Dict[str, Any]]:
    """All market rows, paginated by the cursor `resumeToken` until the
    envelope stops issuing one (amendment 2026-12-19 item 2 — transport
    only; the default listing includes matured markets, verified live
    2026-12-19)."""
    fetch_fn = fetch_fn or fetch_json
    rows: List[Dict[str, Any]] = []
    token: Optional[str] = None
    for _ in range(MAX_PAGES):
        url = f"{spec.BOROS_MARKETS}?limit={spec.BOROS_PAGE_LIMIT}"
        if token:
            url += "&resumeToken=" + urllib.parse.quote(token, safe="")
        page = fetch_fn(url)
        batch = page.get("results", []) if isinstance(page, dict) else page
        if not batch:
            break
        rows.extend(batch)
        token = (page.get("resumeToken") if isinstance(page, dict)
                 else None)
        if not token:
            break
    return rows


@dataclass
class BorosMarket:
    market_id: int
    name: str
    asset: str                # underlyingSymbol/assetSymbol, upper
    venue: str                # platform.name/platformName, lower ("hl-gate" on spreads)
    venue_b: str              # "" for plain YU; the B venue on spread markets
    maturity_ms: int
    is_spread: bool
    best_bid: Optional[float]  # decimal APR — None when the row carries
    best_ask: Optional[float]  # no two-sided quote (matured markets)
    floating_apr: Optional[float]
    notional_oi: Optional[float]
    taker_fee: float          # already /1e18
    settle_fee: float         # already /1e18
    state: str


def _f(x: Any) -> Optional[float]:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _venue_b_of(venue: str, name: str) -> str:
    """Spread markets carry platformName like 'HL-GATE' -> 'gate'."""
    if venue.startswith("hl-"):
        return venue.split("-", 1)[1]
    # fallback: second leg of 'Hyperliquid X - Venue Y'
    if " - " in name:
        leg2 = name.split(" - ", 1)[1].split(" ", 1)[0].lower()
        for v in spec.B_VENUES:
            if leg2.startswith(v):
                return v
    return ""


# config.status numeric enum (OpenAPI spec of apis/v1) -> legacy state
# vocabulary. Owner-adjudicated (amendment 2026-12-19 item 3): GOOD is
# "Normal"; anything else is "not Normal" exactly like any legacy
# state != "Normal" — pause/close-only/alo rows are ineligible for
# entry, trigger the same delisted-anomaly close pre-maturity, and add
# no new rules.
_STATUS_STATE = {0: "PAUSED", 1: "CLOSE_ONLY", 2: "Normal", 3: "ALO"}


def _state_of(r: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    """Legacy rows carry an explicit `state` string; the migrated API
    replaced it with numeric config.status. Missing/unknown status is
    fail-closed — never "Normal"."""
    raw = r.get("state")
    if raw:
        return str(raw)
    return _STATUS_STATE.get(cfg.get("status"), "UNKNOWN")


def parse_markets(rows: List[Dict[str, Any]]) -> List[BorosMarket]:
    """Universe filter (§Phase-1.1): keep markets with a Hyperliquid leg
    (name starts 'Hyperliquid ' — plain YU or 'Hyperliquid X - Venue Y'
    spreads) plus the plain YU markets of the B venues. Everything else
    is dropped before evaluation. Parses both the legacy row shape
    (stored snapshots) and the migrated apis/v1 shape."""
    out: List[BorosMarket] = []
    for r in rows:
        im = r.get("imData") or {}
        md = r.get("metadata") or {}
        name = str(im.get("name") or "")
        venue = str((r.get("platform") or {}).get("name")
                    or md.get("platformName") or "").lower()
        is_spread = bool(md.get("isSpreadMarket"))
        is_hl_leg = name.startswith(spec.HL_PREFIX)
        is_b_yu = venue in spec.B_VENUES and not is_spread
        if not (is_hl_leg or is_b_yu):
            continue
        try:
            maturity_ms = int(float(im["maturity"]) * 1000)
            market_id = int(r["marketId"])
        except (KeyError, TypeError, ValueError):
            continue
        data = r.get("data") or {}
        cfg = r.get("config") or {}
        ext = r.get("extConfig") or {}
        out.append(BorosMarket(
            market_id=market_id, name=name,
            asset=str(md.get("underlyingSymbol")
                      or md.get("assetSymbol") or "").upper(),
            venue=venue,
            venue_b=_venue_b_of(venue, name) if is_spread else "",
            maturity_ms=maturity_ms,
            is_spread=is_spread,
            # an absent quote stays None — coercing to 0.0 would invent
            # a price (matured markets drop bestBid/bestAsk but keep
            # status GOOD; amendment 2026-12-19 item 4)
            best_bid=_f(data.get("bestBid")),
            best_ask=_f(data.get("bestAsk")),
            floating_apr=_f(data.get("floatingApr")),
            notional_oi=_f(data.get("notionalOI")),
            taker_fee=(_f(cfg.get("takerFee")) or 0.0) / 1e18,
            settle_fee=(_f(ext.get("settleFeeRate")) or 0.0) / 1e18,
            state=_state_of(r, cfg)))
    return out
