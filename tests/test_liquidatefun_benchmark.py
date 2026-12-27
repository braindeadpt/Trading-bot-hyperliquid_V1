"""Liquidate.Fun B1/B2 benchmark tests — owner directive 2026-12-19.

B1 holds timing fixed and randomises direction. B2 holds the per-trade
symbol/side/exit parameters fixed and randomises entry timing on the model's
valid cadence. Both replay SL/TP/hold through the ledger's shared exit scan.
The mandated control: an always-short book in a falling market can clear B1
on direction alone, but must NOT clear B2 because random shorts in the same
falling tape benefit from the same drift.
"""
from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.research.liquidatefun.paper import MINUTE_MS, PaperLedger

pytestmark = pytest.mark.unit

HOUR_MS = 3_600_000


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


T0 = ms("2026-12-19T10:00:00Z")


def make_bot_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE candles_1m (symbol TEXT, timestamp_ms INTEGER,"
        " open REAL, high REAL, low REAL, close REAL, volume REAL,"
        " PRIMARY KEY (symbol, timestamp_ms))")
    con.commit()
    return con


def insert_candles(bot: sqlite3.Connection, symbol: str, start_ms: int,
                   minutes: int, base: float = 100.0, drift: float = 0.0) -> None:
    px = base
    for i in range(minutes):
        px *= (1.0 + drift)
        ts = start_ms + i * MINUTE_MS
        bot.execute(
            "INSERT OR REPLACE INTO candles_1m"
            " (symbol, timestamp_ms, open, high, low, close, volume)"
            " VALUES (?,?,?,?,?,?,?)",
            (symbol, ts, px * 0.999, px * 1.001, px * 0.998, px, 10.0))
    bot.commit()


def write_book(ledger: PaperLedger, model: str, n: int, *, side: str = "short",
               start: int = T0, spacing_ms: int = 5 * HOUR_MS,
               duration_ms: int = 2 * HOUR_MS) -> None:
    """Write n non-overlapping closed winners directly through the ledger."""
    for i in range(n):
        entry = start + i * spacing_ms
        assert ledger.open_position(model, "BTC", side, entry, 100.0) is not None
        pos = ledger.get_open_position(model, "BTC")
        assert pos is not None
        exit_price = 80.0 if side == "short" else 120.0
        ledger.close_position(pos, entry + duration_ms, exit_price, "time",
                              0.0, [], 0)


def test_b2_random_timing_is_deterministic_and_defaults_to_1000_replicas(tmp_path):
    from src.research.liquidatefun.benchmark import RandomBenchmark

    bot = make_bot_db(tmp_path / "bot.db")
    insert_candles(bot, "BTC", T0 - HOUR_MS, 10 * 24 * 60, drift=-0.0002)
    bot.close()
    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    write_book(ledger, "M1", 5)

    bench = RandomBenchmark(ledger, tmp_path / "bot.db")
    a = bench.run("M1")
    b = bench.run("M1")

    assert a["b1"]["n_replicas"] == 1000
    assert a["b2"]["n_replicas"] == 1000
    assert a["b2"]["seed"] == b["b2"]["seed"]
    assert a["b2"]["p95"] == b["b2"]["p95"]
    assert a["b2"]["percentile_of_real"] == b["b2"]["percentile_of_real"]
    assert "random entry" in a["b2"]["method"]


@pytest.mark.parametrize("bars", [0, 1])
def test_incomplete_controls_never_publish_a_powered_verdict(tmp_path, bars):
    from src.research.liquidatefun.benchmark import run_and_persist_benchmarks

    ledger = PaperLedger(tmp_path / "paper.db")
    write_book(ledger, "M1", 30)
    bot = make_bot_db(tmp_path / "bot.db")
    if bars:
        insert_entry_proxy_candle(bot)
    bot.close()
    with pytest.raises(ValueError, match="incomplete replay"):
        run_and_persist_benchmarks(
            ledger, tmp_path / "recorder.db", tmp_path / "bot.db",
            models=("M1",), start_path=tmp_path / "start.json", n_replicas=10)
    assert ledger.latest_benchmark("M1") is None
    ledger.close()


def test_empty_b2_blocks_verdict_even_with_complete_b1(tmp_path, monkeypatch):
    import random
    from src.research.liquidatefun.benchmark import RandomBenchmark

    ledger = PaperLedger(tmp_path / "paper.db")
    write_book(ledger, "M1", 30)
    bot = make_bot_db(tmp_path / "bot.db")
    # All real entries can exit, but the first timing slot has no prior
    # candle. Force that slot in B2 to exercise F-08 independently of B1.
    insert_candles(bot, "BTC", T0, 7 * 24 * 60, drift=-0.001)
    bot.close()
    monkeypatch.setattr(random.Random, "choice", lambda self, seq: seq[0])
    with pytest.raises(ValueError, match="B2 incomplete replay"):
        RandomBenchmark(ledger, tmp_path / "bot.db").run("M1", n_replicas=3)
    ledger.close()


@pytest.mark.parametrize("unpriced_per_replica", [(1, 1), (30, 0)])
def test_b2_excludes_missing_entries_but_requires_every_replica_pf(
        tmp_path, monkeypatch, unpriced_per_replica):
    import random
    from src.research.liquidatefun.benchmark import RandomBenchmark

    ledger = PaperLedger(tmp_path / "paper.db")
    write_book(ledger, "M1", 30)
    bot = make_bot_db(tmp_path / "bot.db")
    insert_candles(bot, "BTC", T0, 7 * 24 * 60, drift=-0.001)
    bot.close()
    # Slot 0 has no prior close. Slot 1 has one. B1 only draws directions.
    slots = iter([int(i >= count) for count in unpriced_per_replica for i in range(30)])

    def choose(_rng, options):
        return options[next(slots)] if options[0] == T0 else options[0]

    monkeypatch.setattr(random.Random, "choice", choose)
    bench = RandomBenchmark(ledger, tmp_path / "bot.db")
    if 30 in unpriced_per_replica:
        with pytest.raises(ValueError, match="B2 incomplete replay: 1/2 PFs"):
            bench.run("M1", n_replicas=2)
    else:
        result = bench.run("M1", n_replicas=2)
        assert result["b2"]["exit_reasons"]["no_entry_price"] == 2
        assert result["b2"]["n_replicas"] == 2
        assert result["b2"]["p95"] is not None
        assert result["verdict"] == "FAIL"
    ledger.close()


def test_m6_b1_same_minute_agent_close_uses_observed_mid_only(tmp_path):
    from src.research.liquidatefun.benchmark import RandomBenchmark, run_and_persist_benchmarks
    from src.research.liquidatefun.paper import exit_fill_price

    ledger = PaperLedger(tmp_path / "paper.db")
    bot = make_bot_db(tmp_path / "bot.db")
    insert_candles(bot, "BTC", T0 - MINUTE_MS, 31 * 60)
    bot.close()
    for i in range(30):
        entry = T0 + i * HOUR_MS + 10_000
        ledger.open_position("M6", "BTC", "long", entry, 100.0, hold_hours=8)
        pos = ledger.get_open_position("M6", "BTC")
        ledger.close_position(pos, entry + 20_000, exit_fill_price(101.0, "long"),
                              "agent", 0.0, [], 0, detail={"execution_mid": 101.0})

    bench = RandomBenchmark(ledger, tmp_path / "bot.db")
    candles = bench._candles_index(["BTC"], T0 - MINUTE_MS, T0 + 31 * HOUR_MS)
    pfs, diag = bench._b1_replicas("M6", ledger.closed_trades("M6"), candles,
                                   seed=1, n_replicas=5)
    assert ledger.n_indep("M6") == 30
    assert len(pfs) == 5
    assert diag["exit_reasons"]["agent"] == 150
    assert min(pfs) > 0  # randomized longs gain at 101, shorts lose
    # B2 cannot observe a post-entry close within 20 s on a one-minute tape.
    with pytest.raises(ValueError, match="M6 B2 incomplete replay: 0/5 PFs"):
        run_and_persist_benchmarks(
            ledger, tmp_path / "recorder.db", tmp_path / "bot.db",
            models=("M6",), start_path=tmp_path / "start.json", n_replicas=5)
    assert ledger.latest_benchmark("M6") is None
    ledger.close()


@pytest.mark.parametrize("detail", ["{}", "bad-json", '{"execution_mid":-1}', '{"execution_mid":NaN}'])
def test_m6_b1_same_minute_agent_close_requires_valid_observed_mid(tmp_path, detail):
    from src.research.liquidatefun.benchmark import RandomBenchmark

    ledger = PaperLedger(tmp_path / "paper.db")
    bench = RandomBenchmark(ledger, tmp_path / "bot.db")
    # Even an entry on a minute boundary cannot use the candle closing
    # 40 seconds after the agent exited, or the real side's slipped fill.
    trade = {"symbol": "BTC", "entry_ts_ms": T0, "entry_mid": 100.0,
             "side": "long", "entry_price": 100.02, "exit_reason": "agent",
             "exit_ts_ms": T0 + 20_000, "exit_price": 101.0, "detail_json": detail}
    candles = {"BTC": ([T0], [120.0], [80.0], [110.0])}
    pfs, diag = bench._b1_replicas("M6", [trade], candles, seed=1, n_replicas=2)
    assert pfs == []
    assert diag["n_unresolved_replays"] == 2
    ledger.close()


@pytest.mark.parametrize("fixed_timing", [True, False])
def test_m6_agent_deadline_ignores_later_candle_extremes(tmp_path, fixed_timing):
    from src.research.liquidatefun.benchmark import RandomBenchmark

    ledger = PaperLedger(tmp_path / "paper.db")
    bench = RandomBenchmark(ledger, tmp_path / "bot.db")
    trade = {"symbol": "BTC", "entry_ts_ms": T0, "entry_mid": 100.0,
             "side": "long", "entry_price": 100.02, "exit_reason": "agent",
             "exit_ts_ms": T0 + 80_000, "detail_json": '{"execution_mid": 99.5}'}
    # The first close is observable and profitable. The second candle would
    # hit both barriers, but only closes 40 s after this replica must exit.
    series = ([T0, T0 + MINUTE_MS], [100.6, 125.0], [100.0, 80.0], [100.5, 80.0])
    pnl, diag = bench._replica_pnl(trade, "long", T0, 100.0, series,
                                   model="M6", fixed_timing=fixed_timing)
    if fixed_timing:
        assert diag["reason"] == "agent"
        assert -8 < pnl < -5
    else:
        assert diag["reason"] == "time"
        assert 3 < pnl < 5
    ledger.close()


@pytest.mark.parametrize("fixed_timing", [True, False])
def test_m6_agent_deadline_cannot_bridge_missing_last_full_minute(tmp_path, fixed_timing):
    from src.research.liquidatefun.benchmark import RandomBenchmark

    ledger = PaperLedger(tmp_path / "paper.db")
    bench = RandomBenchmark(ledger, tmp_path / "bot.db")
    trade = {"symbol": "BTC", "entry_ts_ms": T0, "entry_price": 100.02,
             "side": "long", "exit_reason": "agent", "exit_ts_ms": T0 + 140_000,
             "detail_json": '{"execution_mid": 102.0}'}
    # The second minute is missing. Neither the stale first close nor the
    # actual agent quote establishes whether a barrier was hit in that minute.
    series = ([T0], [100.1], [99.9], [100.0])
    pnl, diag = bench._replica_pnl(trade, "long", T0, 100.0, series,
                                   model="M6", fixed_timing=fixed_timing)
    assert pnl is None
    assert diag["unresolved"]
    ledger.close()


def test_missing_market_exit_has_no_synthetic_pnl(tmp_path):
    from src.research.liquidatefun.benchmark import RandomBenchmark

    ledger = PaperLedger(tmp_path / "paper.db")
    write_book(ledger, "M1", 1)
    out = RandomBenchmark(ledger, tmp_path / "bot.db").run("M1", n_replicas=3)
    assert out["verdict"] == "INCONCLUSIVO"
    assert out["b1"]["n_unresolved_replays"] == 3
    assert out["b1"]["n_replicas"] == 0
    assert out["b1"]["p99"] is None
    ledger.close()


def test_daemon_retries_after_backfill_without_changing_trades(tmp_path):
    import json
    from src.research.liquidatefun.daemon import PaperDaemon

    start = tmp_path / "start.json"
    start.write_text(json.dumps({"start_date": "2026-12-19", "amendment_commit": "abc",
                                 "window_end": "2026-12-26"}), encoding="utf-8")
    ledger = PaperLedger(tmp_path / "paper.db")
    write_book(ledger, "M1", 30)
    original = ledger.closed_trades("M1")
    bot = make_bot_db(tmp_path / "bot.db")
    daemon = PaperDaemon(ledger, models=("M1",), start_path=start,
                         bot_db=tmp_path / "bot.db", recorder_db=tmp_path / "recorder.db")
    end = ms("2026-12-26T00:00:00Z")
    try:
        assert not daemon._ensure_window_benchmark("M1", end)
        assert ledger.latest_benchmark("M1") is None
        insert_candles(bot, "BTC", T0 - MINUTE_MS, 7 * 24 * 60, drift=-0.001)
        assert daemon._ensure_window_benchmark("M1", end + MINUTE_MS)
        assert not daemon._ensure_window_benchmark("M1", end + 2 * MINUTE_MS)
        assert ledger.latest_benchmark("M1")["verdict"] == "FAIL"
        assert ledger.closed_trades("M1") == original
    finally:
        bot.close()
        daemon.close()
        ledger.close()


def test_valid_entry_slots_use_each_models_cadence():
    from src.research.liquidatefun.benchmark import valid_entry_slots

    start = ms("2026-12-19T10:00:00Z")
    end = start + 3 * HOUR_MS

    m1 = valid_entry_slots("M1", start, end)
    assert m1[0] == start
    assert all((b - a) == 5 * MINUTE_MS for a, b in zip(m1, m1[1:]))

    m3 = valid_entry_slots("M3", start, end)
    assert m3[0] == start + 5 * MINUTE_MS
    assert all(ts % HOUR_MS == 5 * MINUTE_MS for ts in m3)
    assert all((b - a) == HOUR_MS for a, b in zip(m3, m3[1:]))

    m4 = valid_entry_slots("M4", start, end)
    assert all(ts % (15 * MINUTE_MS) == 0 for ts in m4)

    m5 = valid_entry_slots("M5", start, end, cadence_minutes=30)
    assert all(ts % (30 * MINUTE_MS) == 0 for ts in m5)


def test_candidato_requires_strict_b1_p99_and_b2_p95():
    from src.research.liquidatefun.benchmark import candidato_passes

    assert candidato_passes(2.0, b1_p99=1.5, b2_p95=1.9) is True
    assert candidato_passes(2.0, b1_p99=1.5, b2_p95=2.0) is False  # strict B2
    assert candidato_passes(2.0, b1_p99=2.0, b2_p95=1.5) is False  # strict B1
    assert candidato_passes(0.9, b1_p99=0.1, b2_p95=0.1) is False  # PF > 1 too


def test_always_short_in_falling_market_passes_b1_but_fails_b2(tmp_path):
    """Owner-mandated control: direction-only luck is not timing skill."""
    from src.research.liquidatefun.benchmark import RandomBenchmark

    bot = make_bot_db(tmp_path / "bot.db")
    # Strongly falling tape: every randomly-timed short replaying the same
    # SL/TP/hold rules wins, so the B2 p95 is itself infinite. B1 still mixes
    # in random longs and keeps a finite p99, which the lossless real book beats.
    insert_candles(bot, "BTC", T0 - 2 * HOUR_MS, 12 * 24 * 60, drift=-0.001)
    bot.close()
    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    write_book(ledger, "M1", 30, side="short")

    out = RandomBenchmark(ledger, tmp_path / "bot.db").run("M1")

    assert out["n_indep"] == 30
    assert out["real_pf"] == math.inf
    assert out["b1"]["p99"] is not None and out["b1"]["p99"] < math.inf
    assert out["real_pf"] > out["b1"]["p99"]  # B1 passes on direction
    assert out["b2"]["p95"] == math.inf
    assert not out["real_pf"] > out["b2"]["p95"]  # B2 does not pass
    assert out["verdict"] == "FAIL"
    assert "B2" in out["cause"]


def write_one_real_trade(ledger: PaperLedger, model: str = "M1",
                         side: str = "long", entry: int = T0,
                         duration_ms: int = 4 * HOUR_MS,
                         exit_price: float = 85.0,
                         **open_kwargs) -> None:
    assert ledger.open_position(model, "BTC", side, entry, 100.0,
                                **open_kwargs) is not None
    pos = ledger.get_open_position(model, "BTC")
    assert pos is not None
    ledger.close_position(pos, entry + duration_ms, exit_price, "time",
                          0.0, [], 0)


def insert_entry_proxy_candle(bot: sqlite3.Connection, entry: int = T0) -> None:
    """Close of the minute before entry — the B2 entry-price proxy."""
    ts = entry - MINUTE_MS
    bot.execute(
        "INSERT OR REPLACE INTO candles_1m"
        " (symbol, timestamp_ms, open, high, low, close, volume)"
        " VALUES (?,?,?,?,?,?,?)",
        ("BTC", ts, 100.0, 100.1, 99.9, 100.0, 10.0))
    bot.commit()


def fill_neutral_tail(bot: sqlite3.Connection, start_ms: int, minutes: int) -> None:
    for i in range(minutes):
        ts = start_ms + i * MINUTE_MS
        bot.execute(
            "INSERT OR REPLACE INTO candles_1m"
            " (symbol, timestamp_ms, open, high, low, close, volume)"
            " VALUES (?,?,?,?,?,?,?)",
            ("BTC", ts, 85.0, 85.2, 84.8, 85.0, 10.0))
    bot.commit()


def test_replica_hitting_tp_exits_at_tp_not_fixed_duration(tmp_path, monkeypatch):
    """A TP touched intrabars ends the replica there; the old fixed-duration
    close would instead hold this long into the 85.0 tail and lose."""
    import random
    from src.research.liquidatefun.benchmark import RandomBenchmark

    def choose_long_or_first(self, seq):
        vals = tuple(seq)
        return "long" if vals == ("long", "short") else vals[0]

    monkeypatch.setattr(random.Random, "choice", choose_long_or_first)

    bot = make_bot_db(tmp_path / "bot.db")
    insert_entry_proxy_candle(bot, T0)
    # Entry fill is 100.02 for a long at mid 100; TP 1.5% is ~101.52 and
    # this first post-entry candle touches it without touching the ~99.02 SL.
    bot.execute(
        "INSERT OR REPLACE INTO candles_1m"
        " (symbol, timestamp_ms, open, high, low, close, volume)"
        " VALUES (?,?,?,?,?,?,?)",
        ("BTC", T0, 100.0, 102.0, 99.5, 101.8, 10.0))
    fill_neutral_tail(bot, T0 + MINUTE_MS, 4 * 60)
    bot.close()
    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    write_one_real_trade(ledger, "M1", side="long", duration_ms=4 * HOUR_MS)

    out = RandomBenchmark(
        ledger, tmp_path / "bot.db",
        window_start_ms=T0, window_end_ms=T0 + 4 * HOUR_MS,
    ).run("M1", n_replicas=3)

    assert out["b1"]["exit_reasons"]["tp"] == 3
    assert out["b1"]["exit_reasons"]["time"] == 0
    assert out["b1"]["p95"] == math.inf
    assert out["b2"]["exit_reasons"]["tp"] == 3
    assert out["b2"]["exit_reasons"]["time"] == 0
    assert out["b2"]["p95"] == math.inf  # one positive TP trade per replica


def test_b2_replica_sl_and_tp_same_candle_counts_sl(tmp_path):
    """The replica inherits the ledger's conservative intrabar tie-break."""
    from src.research.liquidatefun.benchmark import RandomBenchmark

    bot = make_bot_db(tmp_path / "bot.db")
    insert_entry_proxy_candle(bot, T0)
    # Both the ~99.02 SL and the ~101.52 TP are inside this one candle; the
    # close is high so a fixed-duration/close-based implementation would not
    # expose the tie-break.
    bot.execute(
        "INSERT OR REPLACE INTO candles_1m"
        " (symbol, timestamp_ms, open, high, low, close, volume)"
        " VALUES (?,?,?,?,?,?,?)",
        ("BTC", T0, 100.0, 102.0, 98.0, 101.8, 10.0))
    fill_neutral_tail(bot, T0 + MINUTE_MS, 4 * 60)
    bot.close()
    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    write_one_real_trade(ledger, "M1", side="long", duration_ms=4 * HOUR_MS)

    out = RandomBenchmark(
        ledger, tmp_path / "bot.db",
        window_start_ms=T0, window_end_ms=T0 + 4 * HOUR_MS,
    ).run("M1", n_replicas=3)

    assert out["b2"]["exit_reasons"]["sl"] == 3
    assert out["b2"]["exit_reasons"]["tp"] == 0
    assert out["b2"]["p95"] == 0.0  # the single trade is a loss in every replica


def test_b2_replay_uses_m5_spec_exit_parameters(tmp_path):
    """A 0.5% M5 spec TP fires even though the M1–M4 default 1.5% TP would
    not; the source is the immutable trade row, not the mutable spec store."""
    from src.research.liquidatefun.benchmark import RandomBenchmark

    bot = make_bot_db(tmp_path / "bot.db")
    insert_entry_proxy_candle(bot, T0)
    bot.execute(
        "INSERT OR REPLACE INTO candles_1m"
        " (symbol, timestamp_ms, open, high, low, close, volume)"
        " VALUES (?,?,?,?,?,?,?)",
        ("BTC", T0, 100.0, 100.65, 99.8, 100.5, 10.0))
    fill_neutral_tail(bot, T0 + MINUTE_MS, 90)
    bot.close()
    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    write_one_real_trade(
        ledger, "M5", side="long", duration_ms=45 * MINUTE_MS,
        sl_pct=0.5, tp_pct=0.5, hold_hours=1.5,
        agent_version="spec-sha")

    out = RandomBenchmark(
        ledger, tmp_path / "bot.db",
        window_start_ms=T0, window_end_ms=T0 + int(1.5 * HOUR_MS),
    ).run("M5", n_replicas=2)

    assert out["b2"]["exit_reasons"]["tp"] == 2
    assert out["b2"]["exit_reasons"]["time"] == 0
    ledger.close()


def test_legacy_closed_trade_exit_parameters_are_backfilled(tmp_path):
    """Rows closed before the explicit trade columns existed inherit the
    immutable values already present on their position row."""
    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    write_one_real_trade(
        ledger, "M5", side="long", duration_ms=45 * MINUTE_MS,
        sl_pct=0.5, tp_pct=0.7, hold_hours=1.25,
        agent_version="spec-sha")
    con = ledger.connect()
    con.execute("UPDATE lf_trades SET sl_price=NULL, tp_price=NULL, hold_ms=NULL")
    con.commit()
    ledger.close()

    reopened = PaperLedger(db_path=tmp_path / "paper.db")
    tr = reopened.closed_trades("M5")[0]
    assert tr["sl_price"] is not None
    assert tr["tp_price"] is not None
    assert tr["hold_ms"] == int(1.25 * HOUR_MS)
    reopened.close()


def test_b2_last_slot_uses_max_hold_not_realized_duration(tmp_path):
    """A real trade that exited after 30m still carries a 4h maximum hold;
    B2 may therefore choose entries only up to window_end − 4h."""
    from src.research.liquidatefun.benchmark import RandomBenchmark

    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    trade = {
        "entry_ts_ms": T0,
        "exit_ts_ms": T0 + 30 * MINUTE_MS,
        "hold_ms": 4 * HOUR_MS,
        "agent_version": None,
    }
    bench = RandomBenchmark(ledger, tmp_path / "bot.db")
    window_end = T0 + 4 * HOUR_MS + 30 * MINUTE_MS

    options, n_fallback = bench._b2_slot_options(
        "M1", [trade], T0, window_end)

    assert n_fallback == 0
    slots, hold_ms = options[0]
    assert hold_ms == 4 * HOUR_MS
    assert slots[-1] == T0 + 30 * MINUTE_MS
    assert slots[-1] + hold_ms == window_end
    ledger.close()


def test_m5_spec_exit_parameters_are_stored_on_the_closed_trade(tmp_path):
    """The benchmark must not reconstruct M5 exits from the mutable spec store:
    the trade itself carries the SL/TP/hold frozen at entry."""
    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    write_one_real_trade(
        ledger, "M5", side="long", duration_ms=45 * MINUTE_MS,
        sl_pct=0.5, tp_pct=0.7, hold_hours=1.25,
        agent_version="spec-sha")

    tr = ledger.closed_trades("M5")[0]
    assert tr["agent_version"] == "spec-sha"
    assert tr["sl_price"] is not None
    assert tr["tp_price"] is not None
    assert tr["hold_ms"] == int(1.25 * HOUR_MS)
    entry = float(tr["entry_price"])
    assert float(tr["sl_price"]) == pytest.approx(entry * 0.995)
    assert float(tr["tp_price"]) == pytest.approx(entry * 1.007)
    ledger.close()


def test_run_and_persist_benchmarks_covers_m1_to_m5(tmp_path):
    from src.research.liquidatefun.benchmark import run_and_persist_benchmarks

    bot = make_bot_db(tmp_path / "bot.db")
    bot.close()
    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    out = run_and_persist_benchmarks(
        ledger, tmp_path / "recorder.db", tmp_path / "bot.db",
        models=("M1", "M2", "M3", "M4", "M5"), n_replicas=2)

    assert set(out) == {"M1", "M2", "M3", "M4", "M5"}
    rows = ledger.connect().execute(
        "SELECT DISTINCT model FROM lf_benchmarks").fetchall()
    assert {r["model"] for r in rows} == {"M1", "M2", "M3", "M4", "M5"}


def test_daemon_waits_for_every_book_flat_before_benchmark(tmp_path):
    """In the multi-model daemon a flat M1 must not start the expensive
    end-of-window computation while M4 still has a position whose exits
    need the same scan loop. Entries are already closed at window_end, so
    waiting for the whole process to flatten loses no information."""
    import json
    from src.research.liquidatefun.daemon import PaperDaemon
    from src.research.liquidatefun.recorder import _SCHEMA as RECORDER_SCHEMA

    rec = sqlite3.connect(str(tmp_path / "recorder.db"))
    rec.executescript(RECORDER_SCHEMA)
    rec.commit()
    rec.close()
    bot = make_bot_db(tmp_path / "bot.db")
    bot.close()
    (tmp_path / "experiment_start.json").write_text(json.dumps({
        "start_date": "2026-12-18", "amendment_commit": "abc",
        "window_end": "2026-12-19T10:00:00Z"}), encoding="utf-8")
    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    assert ledger.open_position("M4", "BTC", "long", T0 - HOUR_MS, 100.0) is not None
    daemon = PaperDaemon(
        ledger, recorder_db=tmp_path / "recorder.db", bot_db=tmp_path / "bot.db",
        thetas_path=tmp_path / "thetas.json",
        start_path=tmp_path / "experiment_start.json",
        models=("M1", "M4"), now_ms=lambda: T0, sleep_s=lambda _s: None)
    try:
        daemon.run_cycle(T0)
        assert ledger.connect().execute(
            "SELECT COUNT(*) c FROM lf_benchmarks").fetchone()["c"] == 0
        pos = ledger.get_open_position("M4", "BTC")
        assert pos is not None
        ledger.close_position(pos, T0, 100.0, "time", 0.0, [], 0)
        daemon.run_cycle(T0 + 5 * MINUTE_MS)
    finally:
        daemon.close()
    rows = ledger.connect().execute(
        "SELECT DISTINCT model FROM lf_benchmarks").fetchall()
    assert {r["model"] for r in rows} == {"M1", "M4"}
    ledger.close()


def test_daemon_records_b1_b2_evidence_once_after_window_end(tmp_path):
    """M1–M4 production path: after window_end + flat book the daemon writes
    one immutable benchmark evidence row per model; later cycles do not roll
    the replicas again."""
    import json
    from src.research.liquidatefun.daemon import PaperDaemon
    from src.research.liquidatefun.recorder import _SCHEMA as RECORDER_SCHEMA

    rec = sqlite3.connect(str(tmp_path / "recorder.db"))
    rec.executescript(RECORDER_SCHEMA)
    rec.commit()
    rec.close()
    bot = make_bot_db(tmp_path / "bot.db")
    bot.close()
    (tmp_path / "experiment_start.json").write_text(json.dumps({
        "start_date": "2026-12-18", "amendment_commit": "abc",
        "window_end": "2026-12-19T10:00:00Z"}), encoding="utf-8")
    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    daemon = PaperDaemon(
        ledger, recorder_db=tmp_path / "recorder.db", bot_db=tmp_path / "bot.db",
        thetas_path=tmp_path / "thetas.json",
        start_path=tmp_path / "experiment_start.json",
        models=("M1", "M4"), now_ms=lambda: T0, sleep_s=lambda _s: None)
    try:
        first = daemon.run_cycle(T0)
        second = daemon.run_cycle(T0 + 5 * MINUTE_MS)
    finally:
        daemon.close()
    rows = ledger.connect().execute(
        "SELECT model, result_json FROM lf_benchmarks ORDER BY model").fetchall()
    assert [r["model"] for r in rows] == ["M1", "M4"]
    assert first["models"]["M1"]["benchmark"] is True
    assert "benchmark" not in second["models"]["M1"]
    assert len(rows) == 2  # once per model — deterministic evidence, no re-rolls
    ledger.close()


# ---------------------------------------------------------------------------
# Owner audit fixes 2026-12-23 — F-08
# ---------------------------------------------------------------------------

def test_b2_missing_entry_candle_never_falls_back_to_real_trade_price(tmp_path, monkeypatch):
    """F-08 red: a random B2 entry without a valid entry-minute close is
    excluded as no_entry_price; the original trade's mid is not a substitute."""
    import random
    from src.research.liquidatefun.benchmark import RandomBenchmark

    monkeypatch.setattr(random.Random, "choice", lambda self, seq: tuple(seq)[-1])
    bot = make_bot_db(tmp_path / "bot.db")
    bot.close()  # deliberately no candles at the randomly chosen instant
    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    write_one_real_trade(
        ledger, "M1", side="long", duration_ms=30 * MINUTE_MS, hold_hours=1.0)

    out = RandomBenchmark(
        ledger, tmp_path / "bot.db",
        window_start_ms=T0, window_end_ms=T0 + 2 * HOUR_MS,
    ).run("M1", n_replicas=2)

    assert out["b2"]["n_entry_price_fallback"] == 0
    assert out["b2"]["exit_reasons"]["no_entry_price"] == 2
    assert out["b2"]["n_replicas"] == 0
    ledger.close()


def test_benchmark_normalizes_close_time_candles(tmp_path):
    """B1/B2 replay must see canonical minute starts even though production
    candle rows are stored at close_time."""
    from src.research.liquidatefun.benchmark import RandomBenchmark

    bot_path = tmp_path / "bot.db"
    bot = make_bot_db(bot_path)
    raw_close_ts = T0 + MINUTE_MS - 1
    bot.execute(
        "INSERT INTO candles_1m (symbol, timestamp_ms, open, high, low, close, volume)"
        " VALUES (?,?,?,?,?,?,?)",
        ("BTC", raw_close_ts, 100.0, 101.0, 99.0, 100.5, 10.0))
    bot.commit()
    bot.close()
    ledger = PaperLedger(db_path=tmp_path / "paper.db")

    bench = RandomBenchmark(ledger, bot_path)
    series = bench._candles_index(["BTC"], T0, T0 + 2 * MINUTE_MS)

    assert series["BTC"][0] == [T0]
    assert series["BTC"][3] == [100.5]
    ledger.close()


def test_b2_window_starts_at_the_models_first_valid_trade(tmp_path):
    """F-08 red: experiment_start's calendar date is not the random-entry
    window start when the model's first valid trade happens later."""
    from src.research.liquidatefun.benchmark import RandomBenchmark

    bot = make_bot_db(tmp_path / "bot.db")
    bot.close()
    ledger = PaperLedger(db_path=tmp_path / "paper.db")
    first_entry = T0 + 2 * HOUR_MS
    write_one_real_trade(
        ledger, "M2", side="long", entry=first_entry,
        duration_ms=30 * MINUTE_MS, hold_hours=1.0)

    out = RandomBenchmark(
        ledger, tmp_path / "bot.db",
        window_start_ms=T0, window_end_ms=T0 + 6 * HOUR_MS,
    ).run("M2", n_replicas=1)

    assert out["b2"]["window_start_ms"] == first_entry
    ledger.close()


# ---------------------------------------------------------------------------
# Owner directive 2026-12-27 — unresolved tolerance up to 5% of replays
# ---------------------------------------------------------------------------

def write_m6_agent_book(ledger: PaperLedger, n: int, *,
                        subminute_close_indices=(), spacing_ms: int = 2 * HOUR_MS,
                        duration_ms: int = 90 * MINUTE_MS) -> list:
    """n independent M6 agent-closed trades; the indexed ones close after
    40 s (never a fully closed minute inside the replica hold)."""
    from src.research.liquidatefun.paper import exit_fill_price

    entries = []
    for i in range(n):
        entry = T0 + i * spacing_ms + 10_000
        entries.append(entry)
        assert ledger.open_position("M6", "BTC", "long", entry, 100.0,
                                    hold_hours=8) is not None
        pos = ledger.get_open_position("M6", "BTC")
        assert pos is not None
        duration = 40_000 if i in subminute_close_indices else duration_ms
        ledger.close_position(pos, entry + duration, exit_fill_price(101.0, "long"),
                              "agent", 0.0, [], 0, detail={"execution_mid": 101.0})
    return entries


def fill_full_candles(bot: sqlite3.Connection, end_ms: int) -> None:
    """Calm complete minute tape from one hour before T0 up to end_ms."""
    minutes = int((end_ms - (T0 - HOUR_MS)) / MINUTE_MS) + 1
    insert_candles(bot, "BTC", T0 - HOUR_MS, minutes)


def test_one_missing_candle_still_yields_a_verdict(tmp_path, monkeypatch):
    """One missing 1m candle — the exact minute a single agent deadline
    needs — leaves a few unresolved replays, far under 5%: the verdict is
    computed, never blocked."""
    import random
    from src.research.liquidatefun.benchmark import RandomBenchmark

    monkeypatch.setattr(random.Random, "choice", lambda self, seq: tuple(seq)[0])
    ledger = PaperLedger(tmp_path / "paper.db")
    entries = write_m6_agent_book(ledger, 30)
    bot = make_bot_db(tmp_path / "bot.db")
    last_exit = entries[-1] + 90 * MINUTE_MS
    fill_full_candles(bot, last_exit + HOUR_MS)
    # The single missing candle: the last fully closed minute before the
    # final trade's agent deadline — exactly what _agent_deadline_mid needs.
    deadline = entries[-1] + 90 * MINUTE_MS
    holed = (deadline // MINUTE_MS - 1) * MINUTE_MS
    bot.execute("DELETE FROM candles_1m WHERE symbol='BTC' AND timestamp_ms=?",
                (holed,))
    bot.commit()
    bot.close()

    out = RandomBenchmark(ledger, tmp_path / "bot.db").run("M6", n_replicas=4)

    assert out["n_indep"] == 30
    assert out["verdict"] in ("CANDIDATO", "FAIL")
    assert out["b1"]["n_unresolved_replays"] == 4  # one trade x 4 replicas
    assert out["b1"]["unresolved_replay_pct"] == pytest.approx(100.0 / 30.0)
    assert out["b1"]["n_replicas"] == 4
    assert out["b2"]["n_replicas"] == 4
    ledger.close()


def test_one_40s_agent_close_among_60_trades_still_yields_a_verdict(tmp_path):
    """The owner reproduction: a single sub-minute agent close can never
    price in B2 (no fully closed minute inside a 40 s hold) — 1/60 of
    replays, under 5%, so the verdict is computed."""
    from src.research.liquidatefun.benchmark import RandomBenchmark

    ledger = PaperLedger(tmp_path / "paper.db")
    entries = write_m6_agent_book(ledger, 60, subminute_close_indices=(7,))
    bot = make_bot_db(tmp_path / "bot.db")
    fill_full_candles(bot, entries[-1] + 90 * MINUTE_MS + HOUR_MS)
    bot.close()

    out = RandomBenchmark(ledger, tmp_path / "bot.db").run("M6", n_replicas=4)

    assert out["n_indep"] == 60
    assert out["verdict"] in ("CANDIDATO", "FAIL")
    # B1 prices the sub-minute close from the recorded execution mid; B2
    # cannot — exactly one trade x every replica, never invented PnL.
    assert out["b1"]["n_unresolved_replays"] == 0
    assert out["b2"]["n_unresolved_replays"] == 4
    assert out["b2"]["unresolved_replay_pct"] == pytest.approx(100.0 / 60.0)
    assert out["b2"]["n_replicas"] == 4
    ledger.close()


def test_unresolved_exactly_at_five_percent_passes(tmp_path):
    """Boundary: 2 sub-minute closes in 40 trades is exactly 5.00% of
    requested replays — the rule blocks only ABOVE the fraction."""
    from src.research.liquidatefun.benchmark import RandomBenchmark

    ledger = PaperLedger(tmp_path / "paper.db")
    entries = write_m6_agent_book(ledger, 40, subminute_close_indices=(3, 21))
    bot = make_bot_db(tmp_path / "bot.db")
    fill_full_candles(bot, entries[-1] + 90 * MINUTE_MS + HOUR_MS)
    bot.close()

    out = RandomBenchmark(ledger, tmp_path / "bot.db").run("M6", n_replicas=4)

    assert out["verdict"] in ("CANDIDATO", "FAIL")
    assert out["b2"]["n_unresolved_replays"] == 8  # 2 trades x 4 replicas
    assert out["b2"]["unresolved_replay_pct"] == pytest.approx(5.0)
    ledger.close()


def test_unresolved_above_five_percent_blocks_the_verdict(tmp_path):
    """3 sub-minute closes in 40 trades is 7.5% of requested replays —
    above the tolerance, the verdict must not be computed."""
    from src.research.liquidatefun.benchmark import RandomBenchmark

    ledger = PaperLedger(tmp_path / "paper.db")
    entries = write_m6_agent_book(ledger, 40, subminute_close_indices=(3, 21, 35))
    bot = make_bot_db(tmp_path / "bot.db")
    fill_full_candles(bot, entries[-1] + 90 * MINUTE_MS + HOUR_MS)
    bot.close()

    with pytest.raises(ValueError, match="M6 B2 incomplete replay"):
        RandomBenchmark(ledger, tmp_path / "bot.db").run("M6", n_replicas=4)
    ledger.close()


def test_replica_without_pf_still_blocks_the_verdict(tmp_path):
    """Every replica PF is still mandatory: a book whose B2 replays never
    price (all sub-minute agent closes) yields no PF at all and blocks,
    independent of the 5% tolerance."""
    from src.research.liquidatefun.benchmark import RandomBenchmark

    ledger = PaperLedger(tmp_path / "paper.db")
    entries = write_m6_agent_book(ledger, 30, subminute_close_indices=tuple(range(30)))
    bot = make_bot_db(tmp_path / "bot.db")
    fill_full_candles(bot, entries[-1] + 90 * MINUTE_MS + HOUR_MS)
    bot.close()

    with pytest.raises(ValueError, match="M6 B2 incomplete replay: 0/4 PFs"):
        RandomBenchmark(ledger, tmp_path / "bot.db").run("M6", n_replicas=4)
    ledger.close()
