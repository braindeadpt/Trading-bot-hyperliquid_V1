"""Liquidate.Fun Phase 3 tests — paper ledger, exit scan, funding, kills,
daemon cycles. Synthetic only, no network, no real DBs.

The hand-computed trade in TestCostsFunding is mirrored line-by-line in the
phase report — the arithmetic IS the spec (frozen prereg §3).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.research.liquidatefun.daemon import PaperDaemon, assert_paper_only
from src.research.liquidatefun.paper import (
    MATURITY_MS,
    MINUTE_MS,
    PaperLedger,
    entry_fill_price,
    exit_fill_price,
    funding_boundaries,
    gross_pnl,
    scan_exit,
    stop_price,
    take_profit_price,
)

pytestmark = pytest.mark.unit

HOUR_MS = 3_600_000


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


T0 = ms("2026-12-18T10:25:00Z")   # aligned 5-min boundary, minute boundary too


# ---------------------------------------------------------------------------
# Harness — synthetic recorder.db / bot.db
# ---------------------------------------------------------------------------

def make_recorder_db(path: Path) -> sqlite3.Connection:
    from src.research.liquidatefun.recorder import Recorder
    con = sqlite3.connect(str(path))
    # reuse the real schema — the daemon must read what the recorder writes
    from src.research.liquidatefun.recorder import _SCHEMA
    con.executescript(_SCHEMA)
    con.commit()
    return con


def make_bot_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE candles_1m (symbol TEXT, timestamp_ms INTEGER,"
        " open REAL, high REAL, low REAL, close REAL,"
        " PRIMARY KEY (symbol, timestamp_ms))")
    con.commit()
    return con


def insert_mid(rec, coin, ts, mid):
    rec.execute("INSERT INTO hl_mids (ts_fetch_ms, coin, mid, ok, cause)"
                " VALUES (?,?,?,?,?)", (ts, coin, mid, 1, None))
    rec.commit()


def insert_snapshot(rec, coin, ts_fetch, as_of, long_liq=12e6, short_liq=4e6,
                    oi_all=35e9, oi_hl=1e9, ok=1):
    rec.execute(
        "INSERT INTO snapshot_cycles (ts_fetch_ms, coin, as_of, age_s, ok, cause,"
        " alerts_json, price_last, long_liq_1h_usd, short_liq_1h_usd, oi_all_usd,"
        " oi_hl_usd, funding_pct, accounts_long_pct, depth_bid_usd, depth_ask_usd)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts_fetch, coin, as_of, 1.0, ok, None, "[]", 40000.0, long_liq, short_liq,
         oi_all, oi_hl, None, None, None, None))
    rec.commit()


def insert_hl_orders(rec, coin, ts_fetch, as_of, buy=25e6, sell=5e6, ok=1):
    rec.execute(
        "INSERT INTO hl_orders_cycles (ts_fetch_ms, coin, as_of, age_s, ok, cause,"
        " alerts_json, ref_price, band_pct, buy_triggers_usd, sell_triggers_usd,"
        " resting_bids_usd, resting_asks_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts_fetch, coin, as_of, 1.0, ok, None, "[]", 40000.0, 1.0, buy, sell,
         None, None))
    rec.commit()


def insert_carry(rec, coin, ts_fetch, as_of, hl_rate_8h=0.01, med_others=0.004,
                 n_venues=20, n_excluded=0, ok=1):
    rec.execute(
        "INSERT INTO carry_cycles (ts_fetch_ms, coin, as_of, age_s, ok, cause,"
        " alerts_json, hl_rate_8h_pct, median_others_8h_pct, n_venues, n_excluded,"
        " excluded_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts_fetch, coin, as_of, 1.0, ok, None, "[]", hl_rate_8h, med_others,
         n_venues, n_excluded, "[]"))
    rec.commit()


def insert_health(rec, ts_fetch, access_until="2027-01-09"):
    rec.execute(
        "INSERT INTO health_cycles (ts_fetch_ms, coin, as_of, age_s, ok, cause,"
        " alerts_json, n_feeds, n_late, worst_feed, worst_lag_s, feeds_json,"
        " quota_used_today, quota_per_day, access_until)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts_fetch, "", None, None, 1, None, "[]", 1, 0, None, None, "{}", 7,
         1000, access_until))
    rec.commit()


def insert_candle(bot, symbol, ts, high, low, close, open_=None):
    bot.execute(
        "INSERT OR REPLACE INTO candles_1m (symbol, timestamp_ms, open, high, low, close)"
        " VALUES (?,?,?,?,?,?)",
        (symbol, ts, open_ or close, high, low, close))
    bot.commit()


@pytest.fixture
def world(tmp_path):
    rec_path = tmp_path / "recorder.db"
    bot_path = tmp_path / "bot.db"
    paper_path = tmp_path / "paper.db"
    rec = make_recorder_db(rec_path)
    bot = make_bot_db(bot_path)
    now = {"t": T0}
    ledger = PaperLedger(db_path=paper_path, now_ms=lambda: now["t"])
    daemon = PaperDaemon(
        ledger, recorder_db=rec_path, bot_db=bot_path,
        thetas_path=tmp_path / "thetas.json",
        start_path=tmp_path / "experiment_start.json",
        now_ms=lambda: now["t"], sleep_s=lambda s: None)
    yield type("W", (), {"rec": rec, "bot": bot, "ledger": ledger,
                         "daemon": daemon, "now": now, "tmp": tmp_path})
    daemon.close()
    ledger.close()
    rec.close()
    bot.close()


def write_thetas(tmp_path, t1=0.01, t2=0.005):
    (tmp_path / "thetas.json").write_text(json.dumps({
        "theta1": {"BTC": t1, "ETH": t1, "SOL": t1},
        "theta2": {"BTC": t2, "ETH": t2, "SOL": t2}}), encoding="utf-8")


def write_start(tmp_path, end="2027-02-07T00:00:00Z"):
    (tmp_path / "experiment_start.json").write_text(json.dumps({
        "start_date": "2026-12-18", "amendment_commit": "abc",
        "window_end": end}), encoding="utf-8")


# ---------------------------------------------------------------------------
# Pure exit scan
# ---------------------------------------------------------------------------

class TestExitScan:
    def pos(self, side="long", entry_ts=T0, sl=39607.92, tp=40608.12):
        return {"entry_ts_ms": entry_ts, "side": side,
                "sl_price": sl, "tp_price": tp}

    def test_long_sl_hit(self):
        # entry minute candle fully post-entry; low touches stop
        candles = [(T0, 40100.0, 39607.92, 39650.0)]
        ev, missing, _gap = scan_exit(self.pos(), candles, T0 + 5 * MINUTE_MS)
        assert ev is not None and ev.reason == "sl"

    def test_long_tp_hit(self):
        candles = [(T0, 40608.12, 39900.0, 40500.0)]
        ev, _m, _g = scan_exit(self.pos(), candles, T0 + 5 * MINUTE_MS)
        assert ev.reason == "tp"

    def test_same_minute_sl_and_tp_counts_sl(self):
        # frozen conservative rule — both levels inside one minute → SL
        candles = [(T0, 40608.12 + 10, 39607.92 - 10, 40000.0)]
        ev, _m, _g = scan_exit(self.pos(), candles, T0 + 5 * MINUTE_MS)
        assert ev.reason == "sl"

    def test_short_rules_mirrored(self):
        pos = self.pos(side="short", sl=40408.08, tp=39407.88)
        candles = [(T0, 40408.08, 39900.0, 40000.0)]  # high hits short SL
        ev, _m, _g = scan_exit(pos, candles, T0 + 5 * MINUTE_MS)
        assert ev.reason == "sl"
        candles2 = [(T0, 40100.0, 39407.88, 39600.0)]  # low hits short TP
        ev2, _m2, _g2 = scan_exit(pos, candles2, T0 + 5 * MINUTE_MS)
        assert ev2.reason == "tp"

    def test_time_exit_at_close_of_4h_minute(self):
        # entry at T0=10:25 boundary; 4h completes 14:25 exactly = close of
        # minute 14:24 — first close >= entry+4h
        entry = T0
        deadline = entry + 4 * HOUR_MS
        last_minute = deadline - MINUTE_MS  # minute 14:24
        candles = []
        t = entry
        while t <= last_minute:
            candles.append((t, 40100.0, 39900.0, 40050.0))  # never hits sl/tp
            t += MINUTE_MS
        ev, _m, _g = scan_exit(self.pos(entry_ts=entry), candles, deadline + HOUR_MS)
        assert ev.reason == "time"
        assert ev.ts_ms == last_minute

    def test_missing_candle_does_not_skip_later_sl(self):
        # minute 1 missing entirely, SL hit in minute 2 — scan must reach it
        candles = [
            (T0, 40100.0, 39900.0, 40000.0),          # minute 0 fine
            (T0 + 2 * MINUTE_MS, 40100.0, 39607.90, 39650.0),  # minute 2 SL
        ]
        ev, missing, _gap = scan_exit(self.pos(), candles, T0 + 10 * MINUTE_MS)
        assert ev.reason == "sl"
        assert missing == 1  # minute 1 counted as missing

    def test_unclosed_minute_never_scanned(self):
        # now = middle of minute T0 — its candle is not closed → no scan
        candles = [(T0, 40608.12 + 10, 39607.92 - 10, 40000.0)]
        ev, _m, _g = scan_exit(self.pos(), candles, T0 + 30_000)
        assert ev is None

    def test_no_candles_no_exit(self):
        ev, missing, _gap = scan_exit(self.pos(), [], T0 + HOUR_MS)
        assert ev is None


class TestFundingBoundaries:
    def test_boundaries_crossed_open(self):
        # entry 10:25, exit 12:47 → boundaries 11:00 and 12:00
        b = funding_boundaries(ms("2026-12-18T10:25:00Z"), ms("2026-12-18T12:47:00Z"))
        assert b == [ms("2026-12-18T11:00:00Z"), ms("2026-12-18T12:00:00Z")]

    def test_no_boundary_short_hold(self):
        b = funding_boundaries(ms("2026-12-18T10:25:00Z"), ms("2026-12-18T10:55:00Z"))
        assert b == []

    def test_entry_exactly_at_boundary_not_charged_for_it(self):
        # entry 11:00:00 sharp — the 11:00 boundary is NOT crossed open
        b = funding_boundaries(ms("2026-12-18T11:00:00Z"), ms("2026-12-18T12:30:00Z"))
        assert b == [ms("2026-12-18T12:00:00Z")]


# ---------------------------------------------------------------------------
# The hand-computed trade — mirrors the report line by line
# ---------------------------------------------------------------------------

class TestCostsFunding:
    def test_long_tp_trade_hand_computed(self, world):
        """mid 40000 → entry fill 40008,000; TP 40608,12 hit in minute T0+5;
        exits at 40608,12×0,9998. Two funding boundaries at 0,01 pct/8h."""
        rec, bot, ledger, daemon = world.rec, world.bot, world.ledger, world.daemon
        write_thetas(world.tmp)
        write_start(world.tmp)
        # data fresh at decision time T0 (as_of slightly before)
        as_of = "2026-12-18T10:24:55Z"
        insert_hl_orders(rec, "BTC", T0 - 5000, as_of, buy=25e6, sell=5e6)
        insert_snapshot(rec, "BTC", T0 - 5000, as_of, oi_hl=1e9)
        insert_carry(rec, "BTC", ms("2026-12-18T10:00:30Z"), "2026-12-18T10:00:20Z",
                     hl_rate_8h=0.01)
        insert_mid(rec, "BTC", T0 - 3000, 40000.0)
        insert_health(rec, T0 - 60000)
        # cycle at T0 — S1 = (25-5)/1000 = 0.02 >= theta 0.01 → long entry
        summary = daemon.run_cycle(T0)
        pos = ledger.get_open_position("M1", "BTC")
        assert pos is not None, f"no position: {summary}"
        # entry fill = 40000 × 1,0002 = 40008,0 exactly
        assert pos["entry_price"] == pytest.approx(40008.0)
        assert pos["qty"] == pytest.approx(1000.0 / 40008.0)
        assert pos["sl_price"] == pytest.approx(40008.0 * 0.99)
        assert pos["tp_price"] == pytest.approx(40008.0 * 1.015)
        assert pos["entry_fee_usd"] == pytest.approx(0.45)

        # TP hit in minute T0+5min: high reaches tp, low stays above sl
        hit_minute = T0 + 5 * MINUTE_MS
        insert_candle(bot, "BTC", hit_minute, high=40608.12, low=40010.0, close=40500.0)
        # also need entry-minute candle not hitting anything
        insert_candle(bot, "BTC", T0, high=40050.0, low=39950.0, close=40020.0)
        eval_t = hit_minute + 5 * MINUTE_MS  # floored to the next 5-min cycle; candles closed
        world.now["t"] = eval_t
        daemon.run_cycle(eval_t)
        pos_after = ledger.get_open_position("M1", "BTC")
        assert pos_after is None  # closed
        trades = ledger.closed_trades("M1")
        assert len(trades) == 1
        tr = trades[0]
        # exit fill = tp × (1 − 0,0002) — slippage against the long being sold
        expected_exit = 40608.12 * 0.9998
        assert tr["exit_reason"] == "tp"
        assert tr["exit_price"] == pytest.approx(expected_exit)
        # gross = qty × (exit − entry)
        expected_gross = (1000.0 / 40008.0) * (expected_exit - 40008.0)
        assert tr["pnl_gross_usd"] == pytest.approx(expected_gross)
        # no hour boundary crossed inside this short hold → funding 0
        assert tr["funding_usd"] == pytest.approx(0.0)
        # net = gross − entry fee − exit fee − funding; exit fee on the
        # EXECUTED notional qty × exit fill, not the fixed 1000
        expected_exit_fee = (1000.0 / 40008.0) * expected_exit * 0.00045
        assert tr["exit_fee_usd"] == pytest.approx(expected_exit_fee)
        expected_net = expected_gross - 0.45 - expected_exit_fee - 0.0
        assert tr["pnl_net_usd"] == pytest.approx(expected_net)

    def test_funding_two_boundaries_long_pays_positive(self, world):
        """Hold crossing 11:00 and 12:00 with carry 0,01 pct/8h → hourly
        0,00125 pct → 0,0125 USD per boundary per 1000 notional, long pays."""
        rec, bot, ledger, daemon = world.rec, world.bot, world.ledger, world.daemon
        write_thetas(world.tmp)
        write_start(world.tmp)
        insert_carry(rec, "BTC", ms("2026-12-18T10:00:30Z"), "2026-12-18T10:00:20Z",
                     hl_rate_8h=0.01)
        insert_mid(rec, "BTC", T0 - 3000, 40000.0)
        pos_id = ledger.open_position("M1", "BTC", "long", T0, 40000.0)
        assert pos_id is not None
        # flat candles all the way — time exit at close of minute 14:24
        t = T0
        deadline = T0 + 4 * HOUR_MS
        while t < deadline:
            insert_candle(bot, "BTC", t, high=40050.0, low=39950.0, close=40010.0)
            t += MINUTE_MS
        eval_t = deadline + 5 * MINUTE_MS
        world.now["t"] = eval_t
        daemon.run_cycle(eval_t)
        trades = ledger.closed_trades("M1")
        assert len(trades) == 1
        tr = trades[0]
        assert tr["exit_reason"] == "time"
        # funding: boundaries 11:00, 12:00, 13:00, 14:00 — 4 × 0,0125 = 0,05 cost
        assert tr["funding_usd"] == pytest.approx(4 * 0.0125)
        detail = json.loads(tr["detail_json"])
        evts = detail["funding_events"]
        assert len(evts) == 4
        assert all(e["rate_pct_h"] == pytest.approx(0.00125) for e in evts)
        # exit at close of minute 14:24 (= deadline − 1min) close 40010 ± slip
        expected_exit = 40010.0 * 0.9998
        assert tr["exit_price"] == pytest.approx(expected_exit)
        expected_gross = (1000.0 / 40008.0) * (expected_exit - 40008.0)
        expected_exit_fee = (1000.0 / 40008.0) * expected_exit * 0.00045
        expected_net = expected_gross - 0.45 - expected_exit_fee - 0.05
        assert tr["pnl_net_usd"] == pytest.approx(expected_net)

    def test_short_receives_positive_funding(self, world):
        rec, bot, ledger, daemon = world.rec, world.bot, world.ledger, world.daemon
        insert_carry(rec, "BTC", ms("2026-12-18T10:00:30Z"), "2026-12-18T10:00:20Z",
                     hl_rate_8h=0.01)
        insert_mid(rec, "BTC", T0 - 3000, 40000.0)
        assert ledger.open_position("M1", "BTC", "short", T0, 40000.0) is not None
        eval_t = ms("2026-12-18T11:30:00Z")
        # no candles at all yet — no exit, but funding accrues across 11:00
        world.now["t"] = eval_t
        daemon.run_cycle(eval_t)
        pos = ledger.get_open_position("M1", "BTC")
        # short: funding negative = receives; one boundary = −0,0125
        assert pos["funding_usd"] == pytest.approx(-0.0125)


class TestPositionRules:
    def test_one_position_per_model_symbol(self, world):
        ledger = world.ledger
        assert ledger.open_position("M1", "BTC", "long", T0, 40000.0) is not None
        # second open refused while first is open
        assert ledger.open_position("M1", "BTC", "short", T0, 40000.0) is None
        # different symbol fine; different model fine
        assert ledger.open_position("M1", "ETH", "long", T0, 2000.0) is not None
        assert ledger.open_position("M2", "BTC", "long", T0, 40000.0) is not None

    def test_no_pyramiding_after_close_allowed(self, world):
        ledger = world.ledger
        pid = ledger.open_position("M1", "BTC", "long", T0, 40000.0)
        pos = ledger.get_open_position("M1", "BTC")
        ledger.close_position(pos, T0 + HOUR_MS, 40100.0, "time", 0.0, [], 0)
        assert ledger.open_position("M1", "BTC", "long", T0 + 2 * HOUR_MS, 40000.0) is not None


class TestEntriesDaemon:
    def fresh_world(self, world, s1_buy=25e6, s1_sell=5e6):
        as_of = "2026-12-18T10:24:55Z"
        insert_hl_orders(world.rec, "BTC", T0 - 5000, as_of, buy=s1_buy, sell=s1_sell)
        insert_snapshot(world.rec, "BTC", T0 - 5000, as_of)
        insert_mid(world.rec, "BTC", T0 - 3000, 40000.0)
        insert_health(world.rec, T0 - 60000)

    def test_m1_short_entry_direction(self, world):
        write_thetas(world.tmp)
        write_start(world.tmp)
        self.fresh_world(world, s1_buy=5e6, s1_sell=25e6)  # S1 = -0.02 → short
        world.daemon.run_cycle(T0)
        pos = world.ledger.get_open_position("M1", "BTC")
        assert pos is not None and pos["side"] == "short"

    def test_m2_entry_continuation_direction(self, world):
        write_thetas(world.tmp)
        write_start(world.tmp)
        # S2 = (12e6 - 4e6)/35e9 = +2.28e-4 >= theta2 5e-5? use tiny theta
        write_thetas(world.tmp, t2=0.0001)
        insert_snapshot(world.rec, "BTC", T0 - 5000, "2026-12-18T10:24:55Z")
        insert_mid(world.rec, "BTC", T0 - 3000, 40000.0)
        insert_health(world.rec, T0 - 60000)
        world.daemon.run_cycle(T0)
        pos = world.ledger.get_open_position("M2", "BTC")
        assert pos is not None and pos["side"] == "short"  # positive → SHORT

    def test_m3_only_at_minute05_cycle(self, world):
        write_start(world.tmp)
        # carry fresh: collected this hour ≤ 10 min ago
        insert_carry(world.rec, "BTC", ms("2026-12-18T10:00:30Z"), "2026-12-18T10:00:20Z",
                     hl_rate_8h=0.01, med_others=0.004)  # S3 = +0.006 ≥ 0.005 → short
        insert_mid(world.rec, "BTC", ms("2026-12-18T10:04:55Z"), 40000.0)
        insert_health(world.rec, T0 - 60000)
        # at the :00 cycle — M3 does not evaluate
        world.daemon.run_cycle(ms("2026-12-18T11:00:00Z"))
        assert world.ledger.get_open_position("M3", "BTC") is None
        # at :05 — evaluates and enters (carry row now 4,5 min old → fresh)
        insert_mid(world.rec, "BTC", ms("2026-12-18T11:04:55Z"), 40000.0)
        insert_carry(world.rec, "BTC", ms("2026-12-18T11:00:30Z"), "2026-12-18T11:00:20Z",
                     hl_rate_8h=0.01, med_others=0.004)
        world.daemon.run_cycle(ms("2026-12-18T11:05:00Z"))
        pos = world.ledger.get_open_position("M3", "BTC")
        assert pos is not None and pos["side"] == "short"

    def write_start_with_end(self, tmp_path, end_iso):
        (tmp_path / "experiment_start.json").write_text(json.dumps({
            "start_date": "2026-12-18", "amendment_commit": "abc",
            "window_end": end_iso}), encoding="utf-8")

    def test_window_end_blocks_new_entries(self, world):
        """Owner directive 2026-12-19: past window_end the direction is still
        recorded for the trail, but no position opens — cause window_end."""
        write_thetas(world.tmp)
        # window already closed before T0 (T0 = 2026-12-18T10:25 UTC)
        self.write_start_with_end(world.tmp, "2026-12-18T10:00:00Z")
        self.fresh_world(world)
        world.daemon.run_cycle(T0)
        assert world.ledger.get_open_position("M1", "BTC") is None
        rows = world.ledger.connect().execute(
            "SELECT * FROM lf_decisions WHERE model='M1' AND symbol='BTC'").fetchall()
        assert len(rows) == 1
        assert rows[0]["decision"] == "long"
        assert rows[0]["dry"] == 0  # the experiment is live — the window ended
        assert rows[0]["cause"] == "window_end"

    def test_window_end_positions_close_by_normal_rules(self, world):
        """A position opened before window_end still exits by SL/TP/hold
        after it — the end gates entries, never exits."""
        write_thetas(world.tmp)
        # end AFTER the entry cycle T0 but BEFORE the exit evaluation
        end_ms = T0 + 2 * MINUTE_MS
        from datetime import datetime, timezone
        end_iso = datetime.fromtimestamp(end_ms / 1000, tz=timezone.utc).isoformat()
        self.write_start_with_end(world.tmp, end_iso)
        rec, bot, ledger, daemon = world.rec, world.bot, world.ledger, world.daemon
        as_of = "2026-12-18T10:24:55Z"
        insert_hl_orders(rec, "BTC", T0 - 5000, as_of, buy=25e6, sell=5e6)
        insert_snapshot(rec, "BTC", T0 - 5000, as_of, oi_hl=1e9)
        insert_carry(rec, "BTC", ms("2026-12-18T10:00:30Z"), "2026-12-18T10:00:20Z",
                     hl_rate_8h=0.01)
        insert_mid(rec, "BTC", T0 - 3000, 40000.0)
        insert_health(rec, T0 - 60000)
        daemon.run_cycle(T0)  # before end → entry opens
        assert ledger.get_open_position("M1", "BTC") is not None
        # TP hit evaluated after the end — must close normally
        hit_minute = T0 + 5 * MINUTE_MS
        insert_candle(bot, "BTC", hit_minute, high=40608.12, low=40010.0, close=40500.0)
        insert_candle(bot, "BTC", T0, high=40050.0, low=39950.0, close=40020.0)
        eval_t = hit_minute + 5 * MINUTE_MS
        world.now["t"] = eval_t
        daemon.run_cycle(eval_t)
        assert ledger.get_open_position("M1", "BTC") is None
        trades = ledger.closed_trades("M1")
        assert len(trades) == 1
        assert trades[0]["exit_reason"] == "tp"

    def test_dry_gate_records_but_never_opens(self, world):
        write_thetas(world.tmp)
        # NO experiment_start.json — dry
        self.fresh_world(world)
        world.daemon.run_cycle(T0)
        assert world.ledger.get_open_position("M1", "BTC") is None
        rows = world.ledger.connect().execute(
            "SELECT * FROM lf_decisions WHERE model='M1' AND symbol='BTC'").fetchall()
        assert len(rows) == 1
        assert rows[0]["decision"] == "long"
        assert rows[0]["dry"] == 1
        assert rows[0]["cause"] == "dry_gate"

    def test_awaiting_calibration_without_thetas(self, world):
        write_start(world.tmp)  # gate open but no thetas.json
        self.fresh_world(world)
        world.daemon.run_cycle(T0)
        assert world.ledger.get_open_position("M1", "BTC") is None
        rows = world.ledger.connect().execute(
            "SELECT * FROM lf_decisions WHERE model='M1' AND symbol='BTC'").fetchall()
        assert rows[0]["cause"] == "awaiting_calibration"
        assert rows[0]["signal"] == pytest.approx(0.02)  # signal still recorded

    def test_mid_stale_over_60s_no_decision(self, world):
        write_thetas(world.tmp)
        write_start(world.tmp)
        as_of = "2026-12-18T10:24:55Z"
        insert_hl_orders(world.rec, "BTC", T0 - 5000, as_of, buy=25e6, sell=5e6)
        insert_snapshot(world.rec, "BTC", T0 - 5000, as_of)
        insert_health(world.rec, T0 - 60000)
        insert_mid(world.rec, "BTC", T0 - 61_000, 40000.0)  # 61 s old
        world.daemon.run_cycle(T0)
        assert world.ledger.get_open_position("M1", "BTC") is None
        rows = world.ledger.connect().execute(
            "SELECT * FROM lf_decisions WHERE model='M1'").fetchall()
        assert rows[0]["decision"] == "not_decided"
        assert rows[0]["cause"] == "mid_stale"

    def test_stale_hl_orders_no_decision(self, world):
        write_thetas(world.tmp)
        write_start(world.tmp)
        # hl_orders as_of 31 min before T0 → stale (> 30 min)
        insert_hl_orders(world.rec, "BTC", T0 - 31 * 60_000, "2026-12-18T09:54:00Z",
                         buy=25e6, sell=5e6)
        insert_snapshot(world.rec, "BTC", T0 - 5000, "2026-12-18T10:24:55Z")
        insert_mid(world.rec, "BTC", T0 - 3000, 40000.0)
        insert_health(world.rec, T0 - 60000)
        world.daemon.run_cycle(T0)
        rows = world.ledger.connect().execute(
            "SELECT * FROM lf_decisions WHERE model='M1'").fetchall()
        assert rows[0]["cause"] == "stale_hl_orders"
        assert world.ledger.get_open_position("M1", "BTC") is None

    def test_stale_snapshot_blocks_m1_and_m2(self, world):
        write_thetas(world.tmp)
        write_start(world.tmp)
        insert_hl_orders(world.rec, "BTC", T0 - 5000, "2026-12-18T10:24:55Z",
                         buy=25e6, sell=5e6)
        # snapshot as_of 16 min ago → stale (> 15)
        insert_snapshot(world.rec, "BTC", T0 - 16 * 60_000, "2026-12-18T10:09:00Z")
        insert_mid(world.rec, "BTC", T0 - 3000, 40000.0)
        insert_health(world.rec, T0 - 60000)
        world.daemon.run_cycle(T0)
        for model in ("M1", "M2"):
            rows = world.ledger.connect().execute(
                "SELECT * FROM lf_decisions WHERE model=?", (model,)).fetchall()
            assert rows[0]["cause"] == "stale_snapshot", model

    def test_stale_carry_blocks_m3(self, world):
        write_start(world.tmp)
        # carry collected 11 min before the :05 decision → stale (> 10)
        insert_carry(world.rec, "BTC", ms("2026-12-18T10:53:00Z"), "2026-12-18T10:52:50Z",
                     hl_rate_8h=0.01, med_others=0.004)
        insert_mid(world.rec, "BTC", ms("2026-12-18T11:04:55Z"), 40000.0)
        insert_health(world.rec, T0 - 60000)
        world.daemon.run_cycle(ms("2026-12-18T11:05:00Z"))
        rows = world.ledger.connect().execute(
            "SELECT * FROM lf_decisions WHERE model='M3'").fetchall()
        assert rows[0]["cause"] == "stale_carry"

    def test_m3_insufficient_venues_no_decision(self, world):
        write_start(world.tmp)
        # n_venues=2, 1 excluded → others = 2-1-1 = 0 < 2
        insert_carry(world.rec, "BTC", ms("2026-12-18T11:00:30Z"), "2026-12-18T11:00:20Z",
                     hl_rate_8h=0.01, med_others=0.004, n_venues=2, n_excluded=1)
        insert_mid(world.rec, "BTC", ms("2026-12-18T11:04:55Z"), 40000.0)
        insert_health(world.rec, T0 - 60000)
        world.daemon.run_cycle(ms("2026-12-18T11:05:00Z"))
        rows = world.ledger.connect().execute(
            "SELECT * FROM lf_decisions WHERE model='M3'").fetchall()
        assert rows[0]["cause"] == "insufficient_venues"

    def test_every_cycle_records_decision_row(self, world):
        write_thetas(world.tmp)
        write_start(world.tmp)
        self.fresh_world(world)
        world.daemon.run_cycle(T0)
        rows = world.ledger.connect().execute(
            "SELECT model, COUNT(*) c FROM lf_decisions GROUP BY model").fetchall()
        counts = {r["model"]: r["c"] for r in rows}
        # M1/M2/M3 × 3 coins at least one row each (M3 only at :05 cycles —
        # T0 is :25 so M3 does not evaluate here)
        assert counts["M1"] == 3
        assert counts["M2"] == 3
        assert "M3" not in counts


class TestKills:
    def test_kill_by_drawdown(self, world):
        ledger = world.ledger
        # 11 catastrophic losses ≈ -250 USD each ≈ -27% of the 10k allocation
        # (long entry fill 40008, exit 30000 → gross ≈ -250,2 before fees)
        for i in range(11):
            ts = T0 - (i + 1) * 8 * HOUR_MS
            ledger.open_position("M1", "BTC", "long", ts, 40000.0)
            pos = ledger.get_open_position("M1", "BTC")
            ledger.close_position(pos, ts + HOUR_MS, 30000.0, "sl", 0.0, [], 0)
        write_start(world.tmp)
        insert_health(world.rec, T0 - 60000)
        insert_mid(world.rec, "BTC", T0 - 3000, 40000.0)
        world.now["t"] = T0 + 30 * HOUR_MS
        world.daemon.run_cycle(T0 + 30 * HOUR_MS)
        st = ledger.get_state("M1")
        assert st["state"] in ("closing", "closed")
        assert "kill_dd" in (st["cause"] or "")

    def test_kill_by_pf(self, world):
        ledger = world.ledger
        # 100+ independent closed trades, losers dominating → PF <= 1.
        # Dense timeline: 1h spacing with 30min holds — no same-symbol overlap,
        # and the eval stays inside the key validity window.
        base = T0
        for i in range(101):
            ts = base + i * HOUR_MS
            ledger.open_position("M1", "BTC", "long", ts, 40000.0)
            pos = ledger.get_open_position("M1", "BTC")
            exitp = 39900.0 if i % 3 else 40100.0  # 2 losers per winner
            ledger.close_position(pos, ts + HOUR_MS // 2, exitp, "time", 0.0, [], 0)
        assert ledger.n_indep("M1") == 101
        pf = ledger.pf_net("M1")
        assert pf is not None and pf <= 1.0
        write_start(world.tmp)
        insert_health(world.rec, T0 - 60000)
        t_eval = base + 101 * HOUR_MS
        world.now["t"] = t_eval
        world.daemon.run_cycle(t_eval)
        st = ledger.get_state("M1")
        assert st["state"] in ("closing", "closed")
        assert "kill_pf" in (st["cause"] or "")

    def test_kill_closes_positions_and_terminal_closed(self, world):
        write_thetas(world.tmp)
        write_start(world.tmp)
        insert_health(world.rec, T0 - 60000)
        insert_mid(world.rec, "BTC", T0 - 3000, 40000.0)
        # heavy realized loss first — 11 catastrophic trades ≈ -27% dd
        for i in range(11):
            ts = T0 - (i + 1) * 8 * HOUR_MS
            world.ledger.open_position("M1", "BTC", "long", ts, 40000.0)
            pos = world.ledger.get_open_position("M1", "BTC")
            world.ledger.close_position(pos, ts + HOUR_MS, 30000.0, "sl", 0.0, [], 0)
        # plus one open position that must be closed out at the mid
        pid = world.ledger.open_position("M1", "ETH", "long", T0 - HOUR_MS, 2000.0)
        insert_mid(world.rec, "ETH", T0 - 3000, 2000.0)
        world.daemon.run_cycle(T0)
        # after closeout the model is terminal closed and positions flat
        assert world.ledger.open_positions("M1") == []
        st = world.ledger.get_state("M1")
        assert st["state"] == "closed"
        trades = world.ledger.closed_trades("M1")
        closeouts = [t for t in trades if "closeout" in (t["exit_reason"] or "")]
        assert len(closeouts) == 1
        # closeout fill = mid adjusted 0,020% AGAINST the position (long sells
        # lower) — §3 slippage applies to every fill, closeout included
        assert closeouts[0]["exit_price"] == pytest.approx(2000.0 * 0.9998)

    def test_key_expiry_inconclusive_never_fail(self, world):
        write_thetas(world.tmp)
        write_start(world.tmp)
        insert_health(world.rec, T0 - 60000, access_until="2026-12-17")  # yesterday
        insert_mid(world.rec, "BTC", T0 - 3000, 40000.0)
        world.daemon.run_cycle(T0)
        st = world.ledger.get_state("M1")
        assert st["state"] == "inconclusive"
        assert "key_expired" in (st["cause"] or "")

    def test_n_indep_counts_all_when_no_overlap(self, world):
        ledger = world.ledger
        for i in range(5):
            ts = T0 + i * 6 * HOUR_MS
            ledger.open_position("M1", "BTC", "long", ts, 40000.0)
            pos = ledger.get_open_position("M1", "BTC")
            ledger.close_position(pos, ts + HOUR_MS, 40100.0, "time", 0.0, [], 0)
        assert ledger.n_indep("M1") == 5

    def test_overlap_clusters_diagnostic(self, world):
        ledger = world.ledger
        # overlapping trades across symbols — BTC [0,2h), ETH [1h,3h)
        ledger.open_position("M1", "BTC", "long", T0, 40000.0)
        pos = ledger.get_open_position("M1", "BTC")
        ledger.close_position(pos, T0 + 2 * HOUR_MS, 40100.0, "time", 0.0, [], 0)
        ledger.open_position("M1", "ETH", "long", T0 + HOUR_MS, 2000.0)
        pos = ledger.get_open_position("M1", "ETH")
        ledger.close_position(pos, T0 + 3 * HOUR_MS, 2010.0, "time", 0.0, [], 0)
        diag = ledger.overlap_clusters("M1")
        assert diag["clusters"] == 1
        assert diag["trades_in_clusters"] == 2


class TestPaperGuard:
    def test_refuses_non_paper(self):
        with pytest.raises(SystemExit):
            assert_paper_only({"mode": "mainnet"})
        with pytest.raises(SystemExit):
            assert_paper_only({"mode": "testnet"})

    def test_refuses_missing_mode(self):
        with pytest.raises(SystemExit):
            assert_paper_only({})
        with pytest.raises(SystemExit):
            assert_paper_only(None)

    def test_accepts_paper(self):
        assert_paper_only({"mode": "paper"})  # no raise


class TestPurePriceMath:
    def test_slippage_against_position(self):
        assert entry_fill_price(40000.0, "long") == pytest.approx(40008.0)
        assert entry_fill_price(40000.0, "short") == pytest.approx(39992.0)
        assert exit_fill_price(40000.0, "long") == pytest.approx(39992.0)
        assert exit_fill_price(40000.0, "short") == pytest.approx(40008.0)

    def test_levels(self):
        assert stop_price(40008.0, "long") == pytest.approx(39607.92)
        assert take_profit_price(40008.0, "long") == pytest.approx(40608.12)
        assert stop_price(40008.0, "short") == pytest.approx(40408.08)
        assert take_profit_price(40008.0, "short") == pytest.approx(39407.88)

    def test_gross_pnl_signs(self):
        assert gross_pnl("long", 1.0, 100.0, 110.0) == pytest.approx(10.0)
        assert gross_pnl("short", 1.0, 100.0, 110.0) == pytest.approx(-10.0)
        assert gross_pnl("short", 1.0, 100.0, 90.0) == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# Phase 3.1 — audit fixes: closeout slippage, maturity verdicts, data gaps
# ---------------------------------------------------------------------------

class TestCloseoutSlippage:
    """Fix 1 — closeout fills obey §3 like every other exit: mid adjusted
    0,020% against the position, taker fee on the executed notional; and the
    candle scan of the same cycle wins over the closeout."""

    def _dd_kill_setup(self, world):
        """11 catastrophic closed trades → dd past 25% on the next eval."""
        write_thetas(world.tmp)
        write_start(world.tmp)
        for i in range(11):
            ts = T0 - (i + 2) * 8 * HOUR_MS
            world.ledger.open_position("M1", "BTC", "long", ts, 40000.0)
            pos = world.ledger.get_open_position("M1", "BTC")
            world.ledger.close_position(pos, ts + HOUR_MS, 30000.0, "sl", 0.0, [], 0)
        insert_health(world.rec, T0 - 60000)

    def test_closeout_long_applies_slippage_and_fee(self, world):
        self._dd_kill_setup(world)
        world.ledger.open_position("M1", "ETH", "long", T0 - HOUR_MS, 2000.0)
        insert_mid(world.rec, "ETH", T0 - 3000, 2000.0)
        world.daemon.run_cycle(T0)
        closeouts = [t for t in world.ledger.closed_trades("M1")
                     if "closeout" in (t["exit_reason"] or "")]
        assert len(closeouts) == 1
        tr = closeouts[0]
        # long closeout sells worse: mid × (1 − 0,0002)
        assert tr["exit_price"] == pytest.approx(2000.0 * 0.9998)
        # fee on the executed notional qty × fill, at 0,045%
        qty = 1000.0 / (2000.0 * 1.0002)
        assert tr["exit_fee_usd"] == pytest.approx(qty * 2000.0 * 0.9998 * 0.00045)
        assert tr["exit_fee_usd"] > 0.4  # materially non-zero — not free

    def test_closeout_short_slippage_direction(self, world):
        self._dd_kill_setup(world)
        world.ledger.open_position("M1", "ETH", "short", T0 - HOUR_MS, 2000.0)
        insert_mid(world.rec, "ETH", T0 - 3000, 2000.0)
        world.daemon.run_cycle(T0)
        closeouts = [t for t in world.ledger.closed_trades("M1")
                     if "closeout" in (t["exit_reason"] or "")]
        assert len(closeouts) == 1
        # short closeout buys worse: mid × (1 + 0,0002)
        assert closeouts[0]["exit_price"] == pytest.approx(2000.0 * 1.0002)

    def test_candle_scan_wins_over_closeout(self, world):
        """SL already touched in a closed minute → the scan closes with
        reason 'sl'; the closeout never sees that position."""
        self._dd_kill_setup(world)
        world.ledger.open_position("M1", "BTC", "long", T0, 40000.0)
        # entry fill 40008 → SL 39607,92; candle of the entry minute closes
        # below it BEFORE the eval cycle — and a mid exists for the closeout
        insert_candle(world.bot, "BTC", T0, high=40050.0, low=39500.0, close=39600.0)
        insert_mid(world.rec, "BTC", T0 + 5 * MINUTE_MS - 3000, 40000.0)
        world.daemon.run_cycle(T0 + 5 * MINUTE_MS)
        trades = world.ledger.closed_trades("M1")
        sl_trades = [t for t in trades if t["exit_reason"] == "sl"
                     and t["entry_ts_ms"] == T0]
        assert len(sl_trades) == 1
        assert sl_trades[0]["exit_price"] == pytest.approx(39607.92 * 0.9998)
        # no closeout row for this position — the scan won
        closeouts = [t for t in trades if "closeout" in (t["exit_reason"] or "")
                     and t["entry_ts_ms"] == T0]
        assert closeouts == []


class TestMaturityVerdicts:
    """Fix 2 — §4: 90 days after the first valid trade entries stop, open
    positions finish by the normal rules, then the terminal verdict:
    KILL | INCONCLUSIVO (n_indep < 30 or key expired) | SEM_KILL — never PASS."""

    FAR_KEY = "2027-08-01"  # beyond T0 + 90 days (≈ 2027-03-18)

    def _independent_trades(self, ledger, n):
        """n small-winner non-overlapping closed trades inside one week."""
        for i in range(n):
            ts = T0 + i * HOUR_MS
            ledger.open_position("M1", "BTC", "long", ts, 40000.0)
            pos = ledger.get_open_position("M1", "BTC")
            ledger.close_position(pos, ts + HOUR_MS // 2, 40100.0, "time",
                                  0.0, [], 0)

    def test_sem_kill_verdict(self, world):
        ledger = world.ledger
        write_thetas(world.tmp)
        write_start(world.tmp, end="2027-08-01T00:00:00Z")
        insert_health(world.rec, T0 - 60000, access_until=self.FAR_KEY)
        self._independent_trades(ledger, 31)
        assert ledger.n_indep("M1") == 31
        first = T0
        ledger.set_state("M1", "running", "init", first_trade_ts_ms=first)
        eval_t = first + MATURITY_MS + HOUR_MS
        world.now["t"] = eval_t
        world.daemon.run_cycle(eval_t)
        st = ledger.get_state("M1")
        assert st["state"] == "closed"
        assert st["verdict"] == "SEM_KILL"

    def test_inconclusivo_low_n_indep(self, world):
        ledger = world.ledger
        write_thetas(world.tmp)
        write_start(world.tmp, end="2027-08-01T00:00:00Z")
        insert_health(world.rec, T0 - 60000, access_until=self.FAR_KEY)
        self._independent_trades(ledger, 10)  # < 30 → never conclusive
        ledger.set_state("M1", "running", "init", first_trade_ts_ms=T0)
        eval_t = T0 + MATURITY_MS + HOUR_MS
        world.now["t"] = eval_t
        world.daemon.run_cycle(eval_t)
        st = ledger.get_state("M1")
        assert st["state"] == "inconclusive"
        assert st["verdict"] == "INCONCLUSIVO"

    def test_kill_before_maturity_verdict_kill(self, world):
        ledger = world.ledger
        write_thetas(world.tmp)
        write_start(world.tmp, end="2027-08-01T00:00:00Z")
        insert_health(world.rec, T0 - 60000, access_until=self.FAR_KEY)
        for i in range(11):
            ts = T0 - (i + 1) * 8 * HOUR_MS
            ledger.open_position("M1", "BTC", "long", ts, 40000.0)
            pos = ledger.get_open_position("M1", "BTC")
            ledger.close_position(pos, ts + HOUR_MS, 30000.0, "sl", 0.0, [], 0)
        ledger.set_state("M1", "running", "init",
                         first_trade_ts_ms=T0 - 20 * 24 * HOUR_MS)
        world.now["t"] = T0
        world.daemon.run_cycle(T0)
        st = ledger.get_state("M1")
        assert st["state"] == "closed"
        assert st["verdict"] == "KILL"

    def test_key_expired_verdict_inconclusivo(self, world):
        write_thetas(world.tmp)
        write_start(world.tmp, end="2027-08-01T00:00:00Z")
        insert_health(world.rec, T0 - 60000, access_until="2026-12-01")  # expired
        world.daemon.run_cycle(T0)
        st = world.ledger.get_state("M1")
        assert st["state"] == "inconclusive"
        assert st["verdict"] == "INCONCLUSIVO"

    def test_entries_stop_after_maturity(self, world):
        ledger = world.ledger
        write_thetas(world.tmp)
        write_start(world.tmp, end="2027-08-01T00:00:00Z")
        insert_health(world.rec, T0 - 60000, access_until=self.FAR_KEY)
        ledger.set_state("M1", "running", "init", first_trade_ts_ms=T0)
        eval_t = T0 + MATURITY_MS + HOUR_MS
        # perfect fresh long-signal rows AT the eval time — irrelevant,
        # the model is past maturity and must not open
        as_of = datetime.fromtimestamp((eval_t - 5000) / 1000, tz=timezone.utc).isoformat()
        insert_hl_orders(world.rec, "BTC", eval_t - 5000, as_of, buy=25e6, sell=5e6)
        insert_snapshot(world.rec, "BTC", eval_t - 5000, as_of)
        insert_mid(world.rec, "BTC", eval_t - 3000, 40000.0)
        world.now["t"] = eval_t
        world.daemon.run_cycle(eval_t)
        assert ledger.get_open_position("M1", "BTC") is None
        assert ledger.open_positions("M1") == []
        st = ledger.get_state("M1")
        assert st["state"] in ("closed", "inconclusive")  # terminal, flat
        assert st["verdict"] == "INCONCLUSIVO"  # zero trades — n_indep < 30

    def test_no_maturity_before_90d(self, world):
        ledger = world.ledger
        write_thetas(world.tmp)
        write_start(world.tmp, end="2027-08-01T00:00:00Z")
        insert_health(world.rec, T0 - 60000, access_until=self.FAR_KEY)
        ledger.set_state("M1", "running", "init", first_trade_ts_ms=T0)
        eval_t = T0 + MATURITY_MS - HOUR_MS  # one hour short of 90 days
        as_of = datetime.fromtimestamp((eval_t - 5000) / 1000, tz=timezone.utc).isoformat()
        insert_hl_orders(world.rec, "BTC", eval_t - 5000, as_of, buy=25e6, sell=5e6)
        insert_snapshot(world.rec, "BTC", eval_t - 5000, as_of)
        insert_mid(world.rec, "BTC", eval_t - 3000, 40000.0)
        world.now["t"] = eval_t
        world.daemon.run_cycle(eval_t)
        assert ledger.get_state("M1")["state"] == "running"
        # entries still live one hour before the deadline
        assert ledger.get_open_position("M1", "BTC") is not None

    def test_open_position_finishes_by_normal_rules_after_maturity(self, world):
        """Position opened before the deadline exits by TP after it; only
        then the verdict is computed."""
        ledger = world.ledger
        write_thetas(world.tmp)
        write_start(world.tmp, end="2027-08-01T00:00:00Z")
        insert_health(world.rec, T0 - 60000, access_until=self.FAR_KEY)
        self._independent_trades(ledger, 31)
        ledger.set_state("M1", "running", "init", first_trade_ts_ms=T0)
        # position entered just before maturity
        entry_t = T0 + MATURITY_MS - 30 * MINUTE_MS
        ledger.open_position("M1", "BTC", "long", entry_t, 40000.0)
        assert ledger.get_open_position("M1", "BTC") is not None
        # first post-maturity cycle: maturing, position still open → no verdict
        eval_t = T0 + MATURITY_MS + HOUR_MS
        insert_mid(world.rec, "BTC", eval_t - 3000, 40000.0)
        insert_candle(world.bot, "BTC", entry_t, high=40050.0, low=39950.0, close=40010.0)
        world.now["t"] = eval_t
        world.daemon.run_cycle(eval_t)
        st = ledger.get_state("M1")
        assert st["state"] == "maturing"
        assert st["verdict"] is None
        # TP candle (entry fill 40008 → TP 40608,12) in the next minutes
        base_min = (entry_t // MINUTE_MS) * MINUTE_MS
        insert_candle(world.bot, "BTC", base_min + MINUTE_MS,
                      high=40608.12, low=40010.0, close=40500.0)
        eval2 = eval_t + 5 * MINUTE_MS
        insert_mid(world.rec, "BTC", eval2 - 3000, 40500.0)
        world.now["t"] = eval2
        world.daemon.run_cycle(eval2)
        trades = [t for t in ledger.closed_trades("M1") if t["exit_reason"] == "tp"]
        assert len(trades) == 1  # normal rule — not closeout, not time
        st = ledger.get_state("M1")
        assert st["state"] == "closed"
        assert st["verdict"] == "SEM_KILL"  # flat now, 31+1 independent ≥ 30


class TestDataGap:
    """Fix 3 — a candle hole of strictly more than 5 missing minutes flags
    the trade (with the duration) in lf_trades; fills never change."""

    def _gap_world(self, world, hole_minutes):
        """Open a long at T0, leave a hole of `hole_minutes` missing candles
        starting at T0+2min, then hit TP after the hole."""
        write_thetas(world.tmp)
        write_start(world.tmp, end="2027-08-01T00:00:00Z")
        insert_health(world.rec, T0 - 60000)
        insert_carry(world.rec, "BTC", ms("2026-12-18T10:00:30Z"),
                     "2026-12-18T10:00:20Z", hl_rate_8h=0.01)
        insert_mid(world.rec, "BTC", T0 - 3000, 40000.0)
        world.ledger.open_position("M1", "BTC", "long", T0, 40000.0)
        insert_candle(world.bot, "BTC", T0, high=40050.0, low=39950.0, close=40010.0)
        insert_candle(world.bot, "BTC", T0 + MINUTE_MS,
                      high=40050.0, low=39950.0, close=40010.0)
        # hole: minutes T0+2 .. T0+2+hole-1 missing; resume with the TP candle
        resume = T0 + (2 + hole_minutes) * MINUTE_MS
        insert_candle(world.bot, "BTC", resume,
                      high=40608.12, low=40010.0, close=40500.0)
        eval_t = resume + 5 * MINUTE_MS
        world.now["t"] = eval_t
        world.daemon.run_cycle(eval_t)
        return world.ledger.closed_trades("M1")

    def test_gap_above_5min_flags_trade(self, world):
        trades = self._gap_world(world, 8)
        assert len(trades) == 1
        tr = trades[0]
        assert tr["exit_reason"] == "tp"  # fill rule unchanged — TP still hits
        assert tr["exit_price"] == pytest.approx(40608.12 * 0.9998)
        assert tr["data_gap"] == 1
        assert tr["data_gap_min"] == 8
        assert tr["missing_candles"] == 8

    def test_gap_exactly_5min_not_flagged(self, world):
        trades = self._gap_world(world, 5)
        assert trades[0]["data_gap"] == 0
        assert trades[0]["data_gap_min"] == 5  # duration still recorded

    def test_no_gap_no_flag(self, world):
        trades = self._gap_world(world, 0)
        assert trades[0]["data_gap"] == 0
        assert trades[0]["data_gap_min"] == 0

    def test_data_gap_stats_counted(self, world):
        self._gap_world(world, 8)
        stats = world.ledger.data_gap_stats("M1")
        assert stats["trades_with_data_gap"] == 1
        assert stats["max_gap_min"] == 8
        assert stats["total_trades"] == 1

    def test_missing_not_double_counted_across_cycles(self, world):
        """Regression: the scan is whole-window — missing_candles must be the
        lifetime count even after several evaluation cycles, not a per-cycle
        accumulation."""
        write_thetas(world.tmp)
        write_start(world.tmp, end="2027-08-01T00:00:00Z")
        insert_health(world.rec, T0 - 60000)
        insert_carry(world.rec, "BTC", ms("2026-12-18T10:00:30Z"),
                     "2026-12-18T10:00:20Z", hl_rate_8h=0.01)
        insert_mid(world.rec, "BTC", T0 - 3000, 40000.0)
        world.ledger.open_position("M1", "BTC", "long", T0, 40000.0)
        insert_candle(world.bot, "BTC", T0, high=40050.0, low=39950.0, close=40010.0)
        # 3-minute hole after the first candle, then flat candles forever
        resume = T0 + 4 * MINUTE_MS
        t = resume
        end = T0 + 30 * MINUTE_MS
        while t < end:
            insert_candle(world.bot, "BTC", t, high=40050.0, low=39950.0, close=40010.0)
            t += MINUTE_MS
        # three evaluation cycles, position never exits
        for k in range(3):
            eval_t = T0 + (10 + 5 * k) * MINUTE_MS
            insert_mid(world.rec, "BTC", eval_t - 3000, 40000.0)
            world.now["t"] = eval_t
            world.daemon.run_cycle(eval_t)
        pos = world.ledger.get_open_position("M1", "BTC")
        assert pos is not None
        assert pos["missing_candles"] == 3  # lifetime — not 3+3+3
        assert pos["max_gap_min"] == 3


@pytest.mark.unit
def test_open_position_unique_across_connections(tmp_path):
    """Two independent PaperLedger connections on the same file (the lf-paper
    and lf-m5 multi-process shape) cannot both open the same model+symbol —
    the second is refused by the database itself, not just the in-process
    check."""
    from src.research.liquidatefun.paper import PaperLedger

    db = tmp_path / "paper.db"
    led_a = PaperLedger(db_path=db)
    led_b = PaperLedger(db_path=db)
    assert led_a.open_position("M1", "BTC", "long", 1_000_000, 40000.0) is not None
    assert led_b.open_position("M1", "BTC", "long", 1_000_000, 40000.0) is None
    rows = list(led_a.connect().execute(
        "SELECT id FROM lf_positions WHERE model='M1' AND symbol='BTC'"
        " AND status='open'"))
    assert len(rows) == 1
    # different symbol and different model still open fine through the
    # same unique index
    assert led_b.open_position("M1", "ETH", "long", 1_000_000, 2000.0) is not None
    assert led_b.open_position("M5", "BTC", "long", 1_000_000, 40000.0) is not None


@pytest.mark.unit
def test_open_position_reopens_after_close_across_connections(tmp_path):
    """The partial index only covers status='open' — after a close, the same
    model+symbol opens again even with the closed rows still in the table."""
    from src.research.liquidatefun.paper import PaperLedger

    db = tmp_path / "paper.db"
    led = PaperLedger(db_path=db)
    pid = led.open_position("M1", "BTC", "long", 1_000_000, 40000.0)
    assert pid is not None
    pos = led.get_open_position("M1", "BTC")
    led.close_position(pos, 2_000_000, 40100.0, "tp", 0.0, [], 0)
    assert led.get_open_position("M1", "BTC") is None
    assert led.open_position("M1", "BTC", "long", 3_000_000, 40000.0) is not None


# ---------------------------------------------------------------------------
# Evaluation instant — B+45 s, the real recorder timing (2026-12-22)
# ---------------------------------------------------------------------------

class TestEvaluationInstant:
    """The recorder writes the allMids row seconds AFTER each 5-min boundary B.
    Evaluating at t=B could therefore only ever see the previous period's mid
    (~5 min old), so every M1/M2/M3 entry died as mid_stale."""

    LAGS_MS = (1_000, 19_000, 40_000)  # 19 s = observed in production

    def _seed(self, world, boundary, lag):
        write_thetas(world.tmp)
        write_start(world.tmp)
        as_of = datetime.fromtimestamp(
            (boundary - 10_000) / 1000, tz=timezone.utc).isoformat()
        insert_health(world.rec, boundary - 60_000)
        insert_hl_orders(world.rec, "BTC", boundary - 5_000, as_of, buy=25e6, sell=5e6)
        insert_snapshot(world.rec, "BTC", boundary - 5_000, as_of,
                        long_liq=1e9, short_liq=0.0)
        insert_carry(world.rec, "BTC", boundary - 5_000, as_of,
                     hl_rate_8h=0.05, med_others=0.004)
        # exactly what production has: last period's mid and this period's
        insert_mid(world.rec, "BTC", boundary - 5 * MINUTE_MS + lag, 39000.0)
        insert_mid(world.rec, "BTC", boundary + lag, 40000.0)

    @pytest.mark.parametrize("lag", LAGS_MS)
    def test_m1_m2_m3_enter_with_real_recorder_timing(self, world, lag):
        boundary = ms("2026-12-18T11:05:00Z")  # the M3 slot too
        self._seed(world, boundary, lag)
        world.now["t"] = boundary + 45_000
        world.daemon.run_cycle()
        for model in ("M1", "M2", "M3"):
            pos = world.ledger.get_open_position(model, "BTC")
            assert pos is not None, model
            assert pos["entry_mid"] == 40000.0
            assert pos["entry_ts_ms"] == boundary + 45_000

    def test_mid_recorded_after_the_instant_is_never_used(self, world):
        boundary = ms("2026-12-18T11:05:00Z")
        self._seed(world, boundary, 50_000)
        world.now["t"] = boundary + 45_000
        world.daemon.run_cycle()
        assert world.ledger.open_positions() == []

    def test_closeout_completes_with_real_recorder_timing(self, world):
        boundary = ms("2026-12-18T11:05:00Z")
        self._seed(world, boundary, 19_000)
        world.ledger.open_position("M1", "BTC", "long", boundary - 60_000, 40000.0)
        world.ledger.set_state("M1", "closing", "kill_dd")
        world.now["t"] = boundary + 45_000
        world.daemon.run_cycle()
        assert world.ledger.open_positions("M1") == []

    def test_loop_evaluates_each_slot_once_at_b45(self, world):
        from src.research.liquidatefun.daemon import CYCLE_MS
        start = ms("2026-12-18T11:00:50Z")
        world.now["t"] = start
        seen = []

        def sleep_s(seconds):
            # wake 5 ms early, like a coarse OS timer can
            world.now["t"] += max(1, int(seconds * 1000) - 5)

        world.daemon._sleep = sleep_s
        world.daemon.run_cycle = lambda: seen.append(world.now["t"])
        world.daemon.run_forever(stop_flag=lambda: len(seen) >= 4)
        slots = [round((t - 45_000) / CYCLE_MS) for t in seen]
        assert slots == [slots[0] + i for i in range(4)]  # none skipped/repeated
        assert all(abs(t - (s * CYCLE_MS + 45_000)) <= 5 for t, s in zip(seen, slots))
        assert seen[0] > start

    def test_entry_minute_is_not_scanned_before_the_entry(self):
        """Entry at :45 — that minute's low predates the entry and must not
        stop the position out; the next full minute does count."""
        pos = {"entry_ts_ms": T0 + 45_000, "side": "long",
               "sl_price": 39600.0, "tp_price": 40600.0}
        pre = (T0, 40100.0, 39000.0, 40000.0)
        ev, missing, _ = scan_exit(pos, [pre], T0 + 5 * MINUTE_MS)
        assert ev is None and missing == 0
        ev, missing, _ = scan_exit(
            pos, [pre, (T0 + MINUTE_MS, 40100.0, 39000.0, 39500.0)], T0 + 5 * MINUTE_MS)
        assert ev is not None and ev.reason == "sl"
        assert ev.ts_ms == T0 + MINUTE_MS and missing == 0


# ---------------------------------------------------------------------------
# Owner audit fixes 2026-12-23 — F-03/F-04/F-05
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_second_close_of_same_position_creates_no_second_trade(tmp_path):
    """F-03 red: close_position is conditional on status='open' inside the
    same transaction; closing an already-closed position row is a no-op."""
    from src.research.liquidatefun.paper import PaperLedger

    led = PaperLedger(db_path=tmp_path / "paper.db")
    assert led.open_position("M1", "BTC", "long", 1_000_000, 40000.0) is not None
    pos = led.get_open_position("M1", "BTC")
    first = led.close_position(pos, 2_000_000, 40100.0, "tp", 0.0, [], 0)
    second = led.close_position(pos, 2_100_000, 40200.0, "tp", 0.0, [], 0)

    assert first is not None
    assert second is None
    rows = led.connect().execute(
        "SELECT COUNT(*) c FROM lf_trades WHERE position_id=?",
        (pos["id"],)).fetchone()
    assert rows["c"] == 1


def test_funding_includes_boundary_at_the_real_exit_close(world):
    """F-04 red: when a scan exit fills at the close of minute 10:59 — the
    real exit instant 11:00 — the 11:00 funding boundary is inside the hold."""
    rec, bot, ledger, daemon = world.rec, world.bot, world.ledger, world.daemon
    write_start(world.tmp)
    insert_carry(rec, "BTC", ms("2026-12-18T10:00:30Z"),
                 "2026-12-18T10:00:20Z", hl_rate_8h=0.01)
    insert_mid(rec, "BTC", T0 - 3000, 40000.0)
    assert ledger.open_position("M1", "BTC", "long", T0, 40000.0) is not None
    insert_candle(bot, "BTC", T0, high=40050.0, low=39950.0, close=40010.0)
    hit_minute = ms("2026-12-18T10:59:00Z")
    insert_candle(bot, "BTC", hit_minute, high=40608.12, low=40010.0, close=40500.0)
    eval_t = ms("2026-12-18T11:05:00Z")
    world.now["t"] = eval_t

    daemon.run_cycle(eval_t)

    trades = ledger.closed_trades("M1")
    assert len(trades) == 1
    tr = trades[0]
    assert tr["exit_reason"] == "tp"
    assert tr["exit_ts_ms"] == ms("2026-12-18T11:00:00Z")
    assert tr["funding_usd"] == pytest.approx(0.0125)
    detail = json.loads(tr["detail_json"])
    assert [e["boundary_ms"] for e in detail["funding_events"]] == [
        ms("2026-12-18T11:00:00Z")]


def test_daemon_normalizes_close_time_candles_before_scan(world):
    """Production candle rows are timestamped at close_time (:59.999). The
    daemon must canonicalize them to minute starts or the post-entry scan is
    one minute late."""
    rec, bot, ledger, daemon = world.rec, world.bot, world.ledger, world.daemon
    write_start(world.tmp)
    entry = T0 + 45_000
    insert_mid(rec, "BTC", entry - 1000, 40000.0)
    assert ledger.open_position("M1", "BTC", "long", entry, 40000.0) is not None
    hit_minute = T0 + MINUTE_MS
    raw_close_ts = hit_minute + MINUTE_MS - 1
    insert_candle(bot, "BTC", raw_close_ts, high=40100.0, low=39000.0, close=39500.0)
    eval_t = hit_minute + MINUTE_MS + 30_000
    world.now["t"] = eval_t

    daemon.run_cycle(eval_t)

    trades = ledger.closed_trades("M1")
    assert len(trades) == 1
    assert trades[0]["exit_reason"] == "sl"
    assert trades[0]["exit_ts_ms"] == hit_minute + MINUTE_MS


def test_key_expiry_after_window_end_does_not_force_inconclusive(world):
    """F-05 red: key expiry after window_end is outside the experiment window
    and cannot terminate the model as INCONCLUSIVO ahead of the B1/B2 verdict."""
    write_start(world.tmp, end="2026-12-18T11:00:00Z")
    insert_health(world.rec, T0 - 60000, access_until="2026-12-19")
    eval_t = ms("2026-12-19T00:30:00Z")
    world.now["t"] = eval_t

    world.daemon.run_cycle(eval_t)

    st = world.ledger.get_state("M1")
    assert st["state"] != "inconclusive"
    assert "key_expired" not in (st["cause"] or "")
    assert st.get("verdict") != "INCONCLUSIVO"
