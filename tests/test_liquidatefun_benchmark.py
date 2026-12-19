"""Liquidate.Fun B1/B2 benchmark tests — owner directive 2026-12-19.

B1 holds timing fixed and randomises direction. B2 holds the per-trade
symbol/side/duration fixed and randomises entry timing on the model's valid
cadence. The mandated control: an always-short book in a falling market can
clear B1 on direction alone, but must NOT clear B2 because random shorts in
the same falling tape benefit from the same drift.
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
    # Strongly falling tape: every randomly-timed short with the same 2h
    # duration wins, so the B2 p95 is itself infinite. B1 still mixes in
    # random longs and keeps a finite p99, which the lossless real book beats.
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
