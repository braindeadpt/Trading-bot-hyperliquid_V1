"""Liquidate.Fun recorder + signals tests — Phase 2, no network.

Fake transport scripts the API; the recorder must write extracted fields
on success and not_decided rows with causes on failure — never backfill,
never invent zeros, never store the full raw payload beyond one compressed
sample per endpoint/day.
"""
from __future__ import annotations

import json
import sqlite3
import zlib
from pathlib import Path
from typing import List

import pytest

from src.research.liquidatefun.client import LiquidateFunClient
from src.research.liquidatefun.recorder import Recorder
from src.research.liquidatefun.signals import (
    extract_hl_orders_fields,
    extract_snapshot_fields,
    s1_order_imbalance,
    s2_liquidation_imbalance,
    s3_funding_dispersion,
)

pytestmark = pytest.mark.unit

FAKE_KEY = "unit-test-fake-key"  # audit-ok: AUDIT-002 — placeholder, not a secret
AS_OF = "2026-12-18T13:00:00Z"
NOW_MS = 1_766_000_000_000  # fixed instant; age math is deterministic


def snapshot_payload():
    return {
        "meta": {"as_of": AS_OF, "alerts": [], "now": AS_OF, "coin": "BTC"},
        "coin": "BTC",
        "price": {"last": 44300.0},
        "liquidations": {"1h": {"long_usd": 12_000_000.0, "short_usd": 4_000_000.0},
                          "24h": {"long_usd": 1.0, "short_usd": 1.0}},
        "open_interest": {"all_exchanges_usd": 35_000_000_000.0,
                           "venues": [{"venue": "Binance", "usd": 7e9},
                                       {"venue": "Hyperliquid", "usd": 1.0e9}]},
        "funding_pct": 0.005,
        "accounts_long_pct": 61.0,
        "depth_within_50bp": {"bid_usd": 90e6, "ask_usd": 80e6},
    }


def hl_orders_payload():
    return {
        "meta": {"as_of": AS_OF, "alerts": [], "coin": "BTC"},
        "band_pct": 1.0, "ref_price": 44304.0,
        "forced_flow_within_band": {
            "buy_triggers_usd": 5_000_000.0, "sell_triggers_usd": 25_000_000.0,
            "resting_bids_usd": 127e6, "resting_asks_usd": 101e6},
        "maps": [], "large_triggers": {},
    }


def carry_payload(null_venue: bool = False):
    exchanges = [
        {"exchange": "Hyperliquid", "rate_8h_pct": 0.010, "rate_pct": 0.00125,
         "interval_h": 1.0},
        {"exchange": "Binance", "rate_8h_pct": 0.008},
        {"exchange": "Bybit", "rate_8h_pct": 0.004},
        {"exchange": "OKX", "rate_8h_pct": 0.006},
    ]
    if null_venue:
        exchanges.append({"exchange": "Deribit", "rate_8h_pct": None})
    return {"meta": {"as_of": AS_OF, "alerts": [], "coin": "BTC"},
            "exchanges": exchanges, "coins": []}


def health_payload(late_feed: bool = False):
    feeds = [{"feed": "price", "lag_s": 1.0, "allow_s": 120, "late": False,
              "last": AS_OF}]
    if late_feed:
        feeds.append({"feed": "entry profiles", "lag_s": 226493.1,
                      "allow_s": 14400, "late": True, "last": "2026-12-15T00:00:00Z"})
    return {"meta": {"as_of": AS_OF, "alerts": [], "now": AS_OF},
            "feeds": feeds,
            "you": {"used_today": 42, "per_day": 2000, "access_until": "2027-01-09"}}


def ok_body(payload: dict) -> bytes:
    return json.dumps(payload).encode("utf-8")


class FakeTransport:
    """Routes by URL path — each endpoint gets its own script."""

    def __init__(self, mapping: dict) -> None:
        self.mapping = mapping
        self.calls: List[str] = []

    def __call__(self, url, headers, timeout, body=None):
        self.calls.append(url)
        for path, item in self.mapping.items():
            if path in url:
                if isinstance(item, Exception):
                    raise item
                return item
        raise AssertionError(f"unmapped url {url}")


def make_recorder(tmp_path: Path, mapping: dict, coins=("BTC",)) -> Recorder:
    client = LiquidateFunClient(
        FAKE_KEY, consumer="collect", transport=FakeTransport(mapping),
        sleep=lambda s: None, budget_path=tmp_path / "budget.json",
        budget_caps={"collect": 50, "m5": 5})
    return Recorder(client, db_path=tmp_path / "recorder.db",
                    coins=coins, now_ms=lambda: NOW_MS, sleep_s=lambda s: None)


def rows(db: Path, table: str) -> list:
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f"SELECT * FROM {table}").fetchall()]
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Pure signals
# ---------------------------------------------------------------------------

class TestSignals:
    def test_s1_sign_and_scale(self):
        # buy 5M - sell 25M = -20M over 1B OI = -0.02
        assert s1_order_imbalance(5e6, 25e6, 1e9) == pytest.approx(-0.02)

    def test_s1_zero_denominator_is_none(self):
        assert s1_order_imbalance(5e6, 25e6, 0) is None
        assert s1_order_imbalance(5e6, 25e6, None) is None

    def test_s2_sign(self):
        assert s2_liquidation_imbalance(12e6, 4e6, 35e9) == pytest.approx(8e6 / 35e9)

    def test_s3_excludes_hl_from_median(self):
        r = s3_funding_dispersion(carry_payload()["exchanges"])
        # others: 0.008, 0.004, 0.006 -> median 0.006; HL 0.010 -> S3 = 0.004
        assert r.median_others_8h_pct == pytest.approx(0.006)
        assert r.value == pytest.approx(0.004)
        assert r.n_in_median == 3
        assert r.excluded == ()

    def test_s3_null_venues_excluded_and_named(self):
        r = s3_funding_dispersion(carry_payload(null_venue=True)["exchanges"])
        assert "Deribit" in r.excluded
        assert r.n_in_median == 3  # Deribit not in the median

    def test_s3_missing_hl_yields_none_value(self):
        r = s3_funding_dispersion([{"exchange": "Binance", "rate_8h_pct": 0.005}])
        assert r.value is None
        assert r.hl_rate_8h_pct is None

    def test_extract_snapshot_fields_real_shape(self):
        f = extract_snapshot_fields(snapshot_payload())
        assert f["oi_hl_usd"] == 1.0e9
        assert f["long_liq_1h_usd"] == 12_000_000.0
        assert f["depth_bid_usd"] == 90e6

    def test_extract_hl_orders_plural_names(self):
        f = extract_hl_orders_fields(hl_orders_payload())
        assert f["buy_triggers_usd"] == 5_000_000.0
        assert f["sell_triggers_usd"] == 25_000_000.0


# ---------------------------------------------------------------------------
# Recorder cycles
# ---------------------------------------------------------------------------

FULL_MAPPING = {
    "/v1/snapshot": (200, {}, ok_body(snapshot_payload())),
    "/v1/hl_orders": (200, {}, ok_body(hl_orders_payload())),
    "/v1/carry": (200, {}, ok_body(carry_payload())),
    "/v1/health": (200, {}, ok_body(health_payload())),
}


class TestRecorderCycles:
    def test_snapshot_writes_extracted_fields_not_raw(self, tmp_path):
        rec = make_recorder(tmp_path, FULL_MAPPING)
        rec.fetch_snapshot("BTC")
        r = rows(tmp_path / "recorder.db", "snapshot_cycles")
        assert len(r) == 1
        row = r[0]
        assert row["ok"] == 1 and row["cause"] is None
        assert row["oi_hl_usd"] == 1.0e9
        assert row["long_liq_1h_usd"] == 12_000_000.0
        assert row["age_s"] is not None  # freshness persisted
        # no raw payload column exists at all
        assert "payload" not in row and "raw" not in row

    def test_s2_recorded_on_snapshot(self, tmp_path):
        rec = make_recorder(tmp_path, FULL_MAPPING)
        rec.fetch_snapshot("BTC")
        sig = rows(tmp_path / "recorder.db", "signals")
        assert len(sig) == 1
        assert sig[0]["s2"] == pytest.approx(8e6 / 35e9)
        assert sig[0]["s1"] is None

    def test_s1_uses_latest_prior_snapshot_oi(self, tmp_path):
        rec = make_recorder(tmp_path, FULL_MAPPING)
        rec.fetch_snapshot("BTC")   # establishes OI 1e9
        rec.fetch_hl_orders("BTC")
        sig = rows(tmp_path / "recorder.db", "signals")
        s1_rows = [s for s in sig if s["s1"] is not None]
        assert len(s1_rows) == 1
        assert s1_rows[0]["s1"] == pytest.approx((5e6 - 25e6) / 1e9)

    def test_s3_recorded_with_exclusions_in_inputs(self, tmp_path):
        mapping = dict(FULL_MAPPING)
        mapping["/v1/carry"] = (200, {}, ok_body(carry_payload(null_venue=True)))
        rec = make_recorder(tmp_path, mapping)
        rec.fetch_carry("BTC")
        sig = rows(tmp_path / "recorder.db", "signals")
        assert sig[0]["s3"] == pytest.approx(0.004)
        inputs = json.loads(sig[0]["inputs_json"])
        assert "Deribit" in inputs["excluded"]
        carry_row = rows(tmp_path / "recorder.db", "carry_cycles")[0]
        assert carry_row["n_excluded"] == 1
        assert "Deribit" in carry_row["excluded_json"]

    def test_failed_cycle_is_a_row_with_cause_never_backfilled(self, tmp_path):
        mapping = dict(FULL_MAPPING)
        mapping["/v1/snapshot"] = (503, {}, b"capacity")
        rec = make_recorder(tmp_path, mapping)
        rec.client._max_retries = 0  # fail immediately
        rec.fetch_snapshot("BTC")
        r = rows(tmp_path / "recorder.db", "snapshot_cycles")
        assert len(r) == 1
        assert r[0]["ok"] == 0
        assert r[0]["cause"] is not None
        assert r[0]["oi_hl_usd"] is None  # zeros are never invented
        # and no signal row exists for the failed cycle
        assert rows(tmp_path / "recorder.db", "signals") == []

    def test_budget_exhaustion_cycle_recorded_not_decided(self, tmp_path):
        rec = make_recorder(tmp_path, FULL_MAPPING)
        # drain the tiny test budget first
        rec.client._budget._caps["collect"] = 0
        rec.fetch_snapshot("BTC")
        r = rows(tmp_path / "recorder.db", "snapshot_cycles")
        assert r[0]["ok"] == 0
        assert r[0]["cause"] == "cap_reached"

    def test_health_cycle_evaluates_feeds_not_alerts(self, tmp_path):
        mapping = dict(FULL_MAPPING)
        mapping["/v1/health"] = (200, {}, ok_body(health_payload(late_feed=True)))
        rec = make_recorder(tmp_path, mapping)
        rec.fetch_health()
        r = rows(tmp_path / "recorder.db", "health_cycles")
        assert len(r) == 1
        assert r[0]["n_late"] == 1  # entry profiles caught feed-by-feed
        assert r[0]["worst_feed"] == "entry profiles"
        assert r[0]["access_until"] == "2027-01-09"
        assert r[0]["quota_used_today"] == 42
        states = json.loads(r[0]["feeds_json"])
        assert states["entry profiles"]["late"] is True
        assert states["price"]["ok"] is True

    def test_raw_sample_once_per_day_compressed(self, tmp_path):
        rec = make_recorder(tmp_path, FULL_MAPPING)
        rec.fetch_snapshot("BTC")
        rec.fetch_snapshot("BTC")  # second same-day fetch — no second sample
        samples = rows(tmp_path / "recorder.db", "raw_samples")
        snap_samples = [s for s in samples if s["endpoint"] == "snapshot"]
        assert len(snap_samples) == 1
        payload = json.loads(zlib.decompress(snap_samples[0]["payload_zlib"]).decode())
        assert payload["coin"] == "BTC"  # the schema sample is real data

    def test_alerts_mark_cycle_degraded(self, tmp_path):
        payload = snapshot_payload()
        payload["meta"]["alerts"] = [{"feed": "x"}]
        mapping = dict(FULL_MAPPING)
        mapping["/v1/snapshot"] = (200, {}, ok_body(payload))
        rec = make_recorder(tmp_path, mapping)
        rec.fetch_snapshot("BTC")
        r = rows(tmp_path / "recorder.db", "snapshot_cycles")
        assert r[0]["ok"] == 0
        assert "meta_alerts" in r[0]["cause"]

    def test_wal_mode_enabled(self, tmp_path):
        rec = make_recorder(tmp_path, FULL_MAPPING)
        rec.connect()
        mode = rec._con.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"


class TestScheduling:
    def test_due_jobs_follow_wall_clock_grid(self, tmp_path):
        rec = make_recorder(tmp_path, FULL_MAPPING, coins=("BTC",))
        # t = 12:05 -> snapshot(10m) due, hl_orders(15m) due, carry+health due,
        # mids(5m) due — 12:05 is an exact 5-min boundary.
        due = rec.due_jobs(12 * 3600 + 5 * 60, {})
        kinds = {e for e, _c in due}
        assert kinds == {"snapshot", "hl_orders", "carry", "health", "mids"}
        # same grid slot again -> nothing new due
        due2 = rec.due_jobs(12 * 3600 + 7 * 60,
                            {f"{e}:{'BTC' if c else ''}": 12 * 3600 + 5 * 60
                             for e, c in due})
        assert due2 == []


class TestHlMids:
    """prereg §2 — allMids captured every 5 min; never counts against the
    Liquidate.Fun budget; missing/degraded rows, never invented mids."""

    def make(self, tmp_path, fetcher, coins=("BTC", "ETH", "SOL")):
        client = LiquidateFunClient(
            FAKE_KEY, consumer="collect", transport=FakeTransport(dict(FULL_MAPPING)),
            sleep=lambda s: None, budget_path=tmp_path / "budget.json",
            budget_caps={"collect": 50, "m5": 5})
        return Recorder(client, db_path=tmp_path / "recorder.db", coins=coins,
                        now_ms=lambda: NOW_MS, sleep_s=lambda s: None,
                        mids_fetcher=fetcher), client

    def test_success_writes_one_row_per_coin(self, tmp_path):
        rec, _ = self.make(tmp_path, lambda: {"BTC": "44300.5", "ETH": 2300.25,
                                              "SOL": "98.1", "DOGE": "0.1"})
        out = rec.fetch_mids()
        assert len(out) == 3
        r = rows(tmp_path / "recorder.db", "hl_mids")
        assert len(r) == 3
        btc = [x for x in r if x["coin"] == "BTC"][0]
        assert btc["mid"] == pytest.approx(44300.5)
        assert btc["ok"] == 1 and btc["cause"] is None
        assert all(x["ts_fetch_ms"] == NOW_MS for x in r)

    def test_missing_coin_is_degraded_row_not_zero(self, tmp_path):
        rec, _ = self.make(tmp_path, lambda: {"BTC": "1.0"})  # ETH/SOL absent
        rec.fetch_mids()
        r = rows(tmp_path / "recorder.db", "hl_mids")
        eth = [x for x in r if x["coin"] == "ETH"][0]
        assert eth["ok"] == 0 and eth["mid"] is None
        assert eth["cause"] == "missing_coin"

    def test_fetch_failure_writes_failure_rows_no_exception(self, tmp_path):
        from src.research.liquidatefun.hl_mids import HlMidsError

        def boom():
            raise HlMidsError("transport: TimeoutError")
        rec, _ = self.make(tmp_path, boom)
        out = rec.fetch_mids()
        assert len(out) == 3
        r = rows(tmp_path / "recorder.db", "hl_mids")
        assert all(x["ok"] == 0 for x in r)
        assert all(x["cause"] == "HlMidsError" for x in r)

    def test_mids_do_not_consume_liquidatefun_budget(self, tmp_path):
        rec, client = self.make(tmp_path, lambda: {"BTC": "1.0", "ETH": "2.0",
                                                   "SOL": "3.0"})
        before = client.calls_today()
        rec.fetch_mids()
        after = client.calls_today()
        assert after == before  # zero LF budget consumed

    def test_mids_due_every_5min_aligned(self, tmp_path):
        rec, _ = self.make(tmp_path, lambda: {"BTC": "1.0"}, coins=("BTC",))
        # 12:03 is not a 5-min boundary-aligned fresh slot vs 12:00 last run;
        # 12:05 is a new slot.
        due1 = rec.due_jobs(12 * 3600 + 3 * 60, {"mids:": 12 * 3600.0})
        assert ("mids", "") not in due1
        due2 = rec.due_jobs(12 * 3600 + 5 * 60, {"mids:": 12 * 3600.0})
        assert ("mids", "") in due2

    def test_run_once_executes_mids_job(self, tmp_path):
        calls = []

        def fetcher():
            calls.append(1)
            return {"BTC": "9.0"}
        rec, _ = self.make(tmp_path, fetcher, coins=("BTC",))
        rec.run_once()
        assert calls  # the fetcher ran inside the due pass
        r = rows(tmp_path / "recorder.db", "hl_mids")
        assert len(r) == 1 and r[0]["mid"] == pytest.approx(9.0)


class TestHlMidsFetch:
    """The fetcher itself — fake opener, no network."""

    def test_parses_real_shape(self):
        from src.research.liquidatefun.hl_mids import fetch_all_mids

        class FakeResp:
            def read(self):
                return json.dumps({"BTC": "44300.5", "ETH": "2300.1",
                                   "@1": "0.5"}).encode()
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        captured = {}

        def opener(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = req.data
            captured["timeout"] = timeout
            return FakeResp()

        mids = fetch_all_mids(opener=opener)
        assert mids["BTC"] == pytest.approx(44300.5)
        assert captured["url"] == "https://api.hyperliquid.xyz/info"
        assert json.loads(captured["body"].decode()) == {"type": "allMids"}
        assert captured["timeout"] is not None

    def test_transport_error_raises_hlmidserror(self):
        from src.research.liquidatefun.hl_mids import HlMidsError, fetch_all_mids

        def opener(req, timeout=None):
            raise TimeoutError("boom")
        with pytest.raises(HlMidsError):
            fetch_all_mids(opener=opener)

    def test_empty_payload_raises(self):
        from src.research.liquidatefun.hl_mids import HlMidsError, fetch_all_mids

        class FakeResp:
            def read(self):
                return b"{}"
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        with pytest.raises(HlMidsError):
            fetch_all_mids(opener=lambda req, timeout=None: FakeResp())
