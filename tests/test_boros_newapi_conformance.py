"""Boros migrated-API conformance tests (forward amendment 2026-12-19).

Pins the owner-adjudicated mappings against the real captured payload
tests/fixtures/boros_shadow/markets_newapi_2026-12-18.json — six
representative live rows: active HL YU (128), the two trade-4 legs
(HYPE Hyperliquid 245 / HYPE Bybit 246), a spread market (242), a
MATURED market without bestBid/bestAsk (2) and a CLOSE_ONLY market
with config.status=1 (35).

Mappings under test (amendment items 1-4):
1. platform.name replaces metadata.platformName;
   metadata.underlyingSymbol replaces metadata.assetSymbol.
2. cursor pagination by resumeToken (transport — covered in
   tests/test_boros_shadow.py::test_pagination_collects_all_pages).
3. config.status==2 (GOOD) is the legacy state "Normal"; any other
   value is not-"Normal".
4. a matured market drops the two-sided quote — the mark at/after
   maturity is the last valid pre-maturity mid observed in the final
   hour before maturity; otherwise the leg is UNMARKED. A missing
   price is never invented.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.boros_shadow import spec
from src.boros_shadow.boros_client import parse_markets
from src.boros_shadow.marks import _mark_yu_leg
from src.boros_shadow.opportunity import evaluate, needed_books

pytestmark = pytest.mark.unit

FIX = (Path(__file__).resolve().parents[0]
       / "fixtures" / "boros_shadow" / "markets_newapi_2026-12-18.json")


def _rows() -> list:
    payload = json.loads(FIX.read_text(encoding="utf-8"))
    if isinstance(payload, dict):            # captured envelope shape
        return payload.get("results", [])
    return payload


def _parsed() -> dict:
    return {m.market_id: m for m in parse_markets(_rows())}


# ─── item 1/3: field mapping + state synthesis ──────────────────────────────

class TestNewApiFieldMapping:
    def test_active_hl_yu_parses(self) -> None:
        m = _parsed()[128]
        assert m.venue == "hyperliquid"
        assert m.asset == "ETH"
        assert not m.is_spread
        assert m.state == "Normal"               # config.status 2 = GOOD
        assert m.best_bid is not None and m.best_ask is not None
        assert m.maturity_ms == 1798156800 * 1000

    def test_trade4_legs_parse_and_are_normal(self) -> None:
        """The open trade 4 (HYPE short-HL/long-Bybit, maturity
        2026-12-25) — both legs must parse as quotable Normal markets."""
        hl, b = _parsed()[245], _parsed()[246]
        assert (hl.venue, hl.asset, hl.state) == ("hyperliquid", "HYPE",
                                                  "Normal")
        assert (b.venue, b.asset, b.state) == ("bybit", "HYPE", "Normal")
        for m in (hl, b):
            assert m.best_bid is not None and m.best_ask is not None
            assert m.maturity_ms == 1798156800 * 1000

    def test_spread_market_parses_with_venue_b(self) -> None:
        m = _parsed()[242]
        assert m.is_spread
        assert m.venue == "hl-gate"
        assert m.venue_b == "gate"
        assert m.asset == "ETH"
        assert m.state == "Normal"

    def test_close_only_is_not_normal(self) -> None:
        """config.status=1 (CLOSE_ONLY) must NOT map to 'Normal' —
        same treatment as any legacy state != 'Normal' (item 3)."""
        m = _parsed()[35]
        assert m.state != "Normal"
        assert m.state == "CLOSE_ONLY"

    def test_missing_status_fails_closed(self) -> None:
        row = {"marketId": 999,
               "imData": {"name": "Hyperliquid BTC 25 Dec 2026",
                          "maturity": 1798156800},
               "metadata": {"underlyingSymbol": "BTC"},
               "platform": {"name": "Hyperliquid"},
               "data": {"bestBid": 0.1, "bestAsk": 0.11},
               "config": {}, "extConfig": {}}
        (m,) = parse_markets([row])
        assert m.state == "UNKNOWN"
        assert m.state != "Normal"

    def test_legacy_row_shape_still_parses(self) -> None:
        """Stored pre-migration snapshots (replayed by the backfill)
        keep the legacy keys — both shapes must parse."""
        legacy = {"marketId": 7,
                  "imData": {"name": "Hyperliquid BTC 14 Nov 2026",
                             "maturity": 1798156800},
                  "metadata": {"isSpreadMarket": False,
                               "platformName": "Hyperliquid",
                               "assetSymbol": "BTC"},
                  "data": {"bestBid": 0.2, "bestAsk": 0.21,
                           "floatingApr": 0.01, "notionalOI": 100.0},
                  "config": {"takerFee": "500000000000000"},
                  "extConfig": {"settleFeeRate": "1000000000000000"},
                  "state": "Normal"}
        (m,) = parse_markets([legacy])
        assert (m.venue, m.asset, m.state) == ("hyperliquid", "BTC",
                                               "Normal")
        assert m.best_bid == pytest.approx(0.2)


# ─── item 4: matured markets drop the quote — never invent a price ──────────

class TestMaturedMarketQuote:
    def test_matured_row_has_no_quote(self) -> None:
        m = _parsed()[2]                     # matured 2025-09-26
        assert m.state == "Normal"           # matured keeps status GOOD
        assert m.best_bid is None
        assert m.best_ask is None

    def test_unquotable_market_never_enters_evaluation(self) -> None:
        """A matured/unquotable row must produce no candidates and no
        crash — None arithmetic would kill the whole pass otherwise."""
        markets = parse_markets(_rows())
        now_ms = 1798156800 * 1000 - 20 * spec.MS_D   # 20d before maturity
        cands = evaluate(markets, {}, now_ms)
        for c in cands:
            for mid in (c.legs.get("hl_yu"), c.legs.get("b_yu"),
                        c.legs.get("spread")):
                assert mid != 2
        # the matured market is out of the needed-books set as well
        assert all("binance" != v or a != "BTC"
                   for v, a in needed_books(markets, now_ms))

    def test_matured_market_excluded_even_inside_maturity_window(self) -> None:
        """Force the matured row inside the 14-90d window: quote-less
        rows are still skipped before any price math."""
        row = [r for r in _rows() if r.get("marketId") == 2][0]
        row = json.loads(json.dumps(row))
        row["imData"]["maturity"] = 1798156800        # unmatured timing
        (m,) = parse_markets([row])
        assert m.best_bid is None
        now_ms = 1798156800 * 1000 - 20 * spec.MS_D
        cands = evaluate([m], {}, now_ms)
        assert cands == []


# ─── item 4: the maturity mark rule ─────────────────────────────────────────

def _yl(market_id: int = 245) -> dict:
    return {"market_id": market_id, "side": "sell", "entry_rate": 0.09,
            "underlying": ["hl"]}


def _row_state(mid_rate=0.095, floating=0.01):
    return {"mid_rate": mid_rate, "floating_apr": floating}


MATURITY = 1798156800 * 1000                 # 2026-12-25 00:00 UTC


class _M:
    """Minimal BorosMarket-shaped stand-in for _mark_yu_leg."""

    def __init__(self, bid, ask, floating=0.01, state="Normal"):
        self.state = state
        self.best_bid = bid
        self.best_ask = ask
        self.floating_apr = floating


class TestMaturityMarkRule:
    def test_pre_maturity_fresh_mid_is_normal(self) -> None:
        row = _M(0.09, 0.10)
        out = _mark_yu_leg(_yl(), row, {}, MATURITY - 2 * spec.MS_H,
                           MATURITY)
        assert out["mid_rate"] == pytest.approx(0.095)
        assert out["stale"] == 0
        assert out["last_fresh_ms"] == MATURITY - 2 * spec.MS_H

    def test_pre_maturity_unpriced_carries_last_mid(self) -> None:
        """Quote missing pre-maturity: the normal stale-carry (existing
        behaviour) — the maturity rule does not apply yet."""
        prev = _row_state(0.095)
        prev["last_fresh_ms"] = MATURITY - 3 * spec.MS_H
        out = _mark_yu_leg(_yl(), _M(None, None), prev,
                           MATURITY - 30 * 60_000, MATURITY)
        assert out["mid_rate"] == pytest.approx(0.095)
        assert out["stale"] == 1

    def test_at_maturity_uses_last_pre_maturity_mid(self) -> None:
        """The close pass: quote gone, last fresh observation in the
        final hour before maturity -> that mid marks the close."""
        prev = _row_state(0.095)
        prev["last_fresh_ms"] = MATURITY - 55 * 60_000   # the :05 pass
        out = _mark_yu_leg(_yl(), _M(None, None), prev,
                           MATURITY + 6 * 60_000, MATURITY)
        assert out["mid_rate"] == pytest.approx(0.095)

    def test_at_maturity_stale_beyond_one_pass_is_unmarked(self) -> None:
        """Last valid mid is hours older than the final pre-maturity
        pass -> the leg goes UNMARKED, never a carried price."""
        prev = _row_state(0.095)
        prev["last_fresh_ms"] = MATURITY - 5 * spec.MS_H
        out = _mark_yu_leg(_yl(), _M(None, None), prev,
                           MATURITY + 6 * 60_000, MATURITY)
        assert out["mid_rate"] is None

    def test_at_maturity_no_prior_observation_is_unmarked(self) -> None:
        out = _mark_yu_leg(_yl(), _M(None, None), {},
                           MATURITY + 6 * 60_000, MATURITY)
        assert out["mid_rate"] is None

    def test_post_maturity_only_observation_does_not_count(self) -> None:
        """A quote observed only AFTER maturity is not a pre-maturity
        price — the rule voids it even when bid/ask are present."""
        out = _mark_yu_leg(_yl(), _M(0.09, 0.10), {},
                           MATURITY + 6 * 60_000, MATURITY)
        assert out["mid_rate"] is None

    def test_zero_mid_never_synthesized_from_missing_quote(self) -> None:
        """Regression guard for the pre-fix behaviour: missing bid/ask
        coerced to 0.0 would have marked the YU at zero and tripped the
        hypothetical-liquidation math."""
        prev = _row_state(0.095)
        prev["last_fresh_ms"] = MATURITY - 55 * 60_000
        out = _mark_yu_leg(_yl(), _M(None, None), prev,
                           MATURITY + 6 * 60_000, MATURITY)
        assert out["mid_rate"] != 0.0
        assert out["mid_rate"] == pytest.approx(0.095)


# ─── item 5: unmeasurable intervals proxy floating to funding ───────────────
# Owner decision 2026-12-19: the 2026-12-03 07:05 -> restart hole is an
# unmeasurable interval — symmetric application of the 2026-10-15
# amendment. The floating must NOT be integrated over the hole at the
# restart day's rate; it is proxied to the measured funding so the
# interval contributes exactly zero mismatch.

import json as _json
from src.boros_shadow.ledger import BorosLedger
from src.boros_shadow.marks import mark_trade

_MS_D = spec.MS_D
_MS_H = spec.MS_H

_NO_FUNDING = lambda *a, **k: []      # noqa: E731 — hermetic


def _mk_trade(led, entry, mat):
    legs = {
        "hl_yu": 1, "b_yu": 2,
        "hl_perp_side": "sell", "b_perp_side": "buy",
        "hl_perp_mid": 100.0, "b_perp_mid": 100.0,
        "hl_perp_px": 99.99, "b_perp_px": 100.01,
        "slip_hl_bps": 1.0, "slip_b_bps": 1.0,
        "hl_bid": 0.20, "hl_ask": 0.21, "b_bid": 0.01, "b_ask": 0.02,
    }
    tid = led.trade_insert({
        "asset": "BTC", "venue_b": "binance", "maturity_ms": mat,
        "structure": "simple", "direction": "short_hl_long_b",
        "state": "open", "entry_ms": entry, "fixed_bruto": 0.18,
        "net_apy": 0.4, "capital_usd": 4000.0, "costs_usd": 23.0,
        "prices_json": _json.dumps(legs)})
    return led.trades_by_state("open")[-1]


def _mk_markets(hl_apr=0.10, b_apr=0.02, mat=None):
    from src.boros_shadow.boros_client import BorosMarket
    mat = mat or (10**13)
    def mk(mid, name, venue, apr):
        return BorosMarket(
            market_id=mid, name=name, asset="BTC", venue=venue,
            venue_b="", maturity_ms=mat, is_spread=False,
            best_bid=0.05, best_ask=0.06, floating_apr=apr,
            notional_oi=100.0, taker_fee=0.0, settle_fee=0.0,
            state="Normal")
    return {1: mk(1, "Hyperliquid BTC 14 Nov 2026", "hyperliquid", hl_apr),
            2: mk(2, "Binance BTCUSDT 14 Nov 2026", "binance", b_apr)}


def _books():
    return {("hyperliquid", "BTC"): ([(99.99, 500.0)], [(100.01, 500.0)]),
            ("binance", "BTC"): ([(99.99, 500.0)], [(100.01, 500.0)])}


class TestGapIntervalProxy:
    """The restart scenario exactly: an old pre-hole mark exists, the
    first post-restart mark lands ~15.7 days later."""

    def test_hole_floating_not_integrated_at_restart_rate(
            self, tmp_path: Path) -> None:
        led = BorosLedger(tmp_path / "b.db")
        entry, mat = 1795000000000, 1798156800000
        t = _mk_trade(led, entry, mat)
        t0 = entry + _MS_H                    # a normal pre-hole pass
        markets, books = _mk_markets(), _books()
        m1 = mark_trade(led, t, markets, books, t0, False, _NO_FUNDING)
        dt = _MS_H / spec.MS_YEAR
        expected_m1 = (-0.10 + 0.02) * 10_000 * dt
        assert m1["floating_usd"] == pytest.approx(expected_m1, rel=1e-6)
        assert all(y["floating_source"] == "boros_floating_apr"
                   for y in _json.loads(m1["yu_json"])["legs"])

        # post-restart pass, 15.7 days of silence later — the hole must
        # contribute NOTHING at the restart day's floatingApr
        t1 = t0 + int(15.7 * _MS_D)
        m2 = mark_trade(led, t, markets, books, t1, False, _NO_FUNDING)
        assert m2["floating_usd"] == pytest.approx(expected_m1, rel=1e-9)
        yu = _json.loads(m2["yu_json"])["legs"]
        assert all(y["floating_source"] == "venue_proxy_gap" for y in yu)
        # control: the pre-amendment pipeline WOULD have added this —
        # non-trivial, so the test genuinely discriminates
        naive = (-0.10 + 0.02) * 10_000 * (15.7 * _MS_D / spec.MS_YEAR)
        assert abs(naive) > 100 * abs(expected_m1)
        led.close()

    def test_hole_floating_cancels_measured_funding(
            self, tmp_path: Path) -> None:
        """Funding over the hole is exact (public venue history); the
        proxied floating cancels it -> zero mismatch, by construction."""
        led = BorosLedger(tmp_path / "b.db")
        entry, mat = 1795000000000, 1798156800000
        t = _mk_trade(led, entry, mat)
        t0 = entry + _MS_H
        markets, books = _mk_markets(), _books()
        mark_trade(led, t, markets, books, t0, False, _NO_FUNDING)
        t1 = t0 + int(15.7 * _MS_D)
        # funding events inside the hole: hl short receives +1.0 x2,
        # b long pays 0.5 (negative rate x long)
        evs = {"hyperliquid": [(t0 + 1000, 0.0001),
                               (t1 - 1000, 0.0001)],
               "binance": [(t0 + 1000, -0.00005)]}
        fund = lambda v, a, t_0, t_1: evs.get(v, [])
        m1 = led.last_mark(t["id"])
        m2 = mark_trade(led, t, markets, books, t1, False, fund)
        d_float = m2["floating_usd"] - m1["floating_usd"]
        d_fund = m2["funding_usd"] - m1["funding_usd"]
        # hl short receives +1.0+1.0=2.0; b long: -(-0.00005)*N=+0.5
        assert d_fund == pytest.approx(2.5)
        assert d_float == pytest.approx(-2.5)     # exact cancellation
        assert d_float + d_fund == pytest.approx(0.0)
        led.close()

    def test_normal_intervals_still_integrate(self, tmp_path: Path) -> None:
        """Regression guard: hourly passes are unaffected — the proxy
        only engages beyond the spec's own 6h data-gap threshold."""
        led = BorosLedger(tmp_path / "b.db")
        entry, mat = 1795000000000, 1798156800000
        t = _mk_trade(led, entry, mat)
        markets, books = _mk_markets(), _books()
        # exactly at the 6h boundary: still measurable
        m = mark_trade(led, t, markets, books, entry + 6 * _MS_H,
                       False, _NO_FUNDING)
        yu = _json.loads(m["yu_json"])["legs"]
        assert all(y["floating_source"] == "boros_floating_apr"
                   for y in yu)
        dt = 6 * _MS_H / spec.MS_YEAR
        assert m["floating_usd"] == pytest.approx(
            (-0.10 + 0.02) * 10_000 * dt, rel=1e-6)
        led.close()
