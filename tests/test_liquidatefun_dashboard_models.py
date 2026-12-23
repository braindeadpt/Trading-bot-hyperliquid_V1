"""Liquidate.Fun Phase 4 dashboard tests — M1–M3 paper models.

Synthetic SQLite only (tmp_path), zero network. The presentation layer must
read paper.db in mode=ro, degrade honestly when it is absent, surface the
model's decision accounting, and archive terminal verdicts in Encerradas.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

import src.research.paper_trades as pt
from src.research.liquidatefun.paper import _SCHEMA, PaperLedger, entry_fill_price

pytestmark = pytest.mark.unit

HOUR_MS = 3_600_000
DAY_MS = 86_400_000


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


NOW = ms("2026-12-18T12:00:00Z")


def mk_paper_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.executescript(_SCHEMA)
    con.commit()
    return con


def insert_state(con, model: str, state: str = "running", cause: str | None = None,
                 first_trade_ts_ms: int | None = None,
                 verdict: str | None = None, nav_peak: float = 10_000.0,
                 since_ms: int = NOW - DAY_MS) -> None:
    con.execute(
        "INSERT OR REPLACE INTO lf_model_state (model, state, cause, since_ms,"
        " nav_peak, first_trade_ts_ms, verdict) VALUES (?,?,?,?,?,?,?)",
        (model, state, cause, since_ms, nav_peak, first_trade_ts_ms, verdict))
    con.commit()


def insert_nav(con, model: str, ts_ms: int, nav: float,
               realized: float = 0.0, unrealized: float = 0.0,
               n_closed: int = 0) -> None:
    con.execute(
        "INSERT INTO lf_nav (ts_ms, model, nav, realized, unrealized, n_closed)"
        " VALUES (?,?,?,?,?,?)",
        (ts_ms, model, nav, realized, unrealized, n_closed))
    con.commit()


def insert_decision(con, model: str, ts_ms: int, decision: str,
                    symbol: str = "BTC", dry: bool = False,
                    cause: str | None = None, signal: float | None = 0.01,
                    theta: float | None = 0.005) -> None:
    con.execute(
        "INSERT INTO lf_decisions (ts_ms, model, symbol, decision, signal,"
        " theta, dry, cause, detail_json) VALUES (?,?,?,?,?,?,?,?,?)",
        (ts_ms, model, symbol, decision, signal, theta, 1 if dry else 0,
         cause, "{}"))
    con.commit()


def insert_open_position(con, model: str, symbol: str = "BTC", side: str = "long",
                         entry_ts_ms: int = NOW - 2 * HOUR_MS,
                         mid: float = 40_000.0) -> None:
    fill = entry_fill_price(mid, side)
    qty = 1_000.0 / fill
    con.execute(
        "INSERT INTO lf_positions (model, symbol, side, qty, notional_usd,"
        " entry_ts_ms, entry_mid, entry_price, sl_price, tp_price,"
        " entry_fee_usd, funding_usd, funding_events_json, last_eval_ts_ms,"
        " missing_candles, max_gap_min, status)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (model, symbol, side, qty, 1_000.0, entry_ts_ms, mid, fill,
         fill * (0.99 if side == "long" else 1.01),
         fill * (1.015 if side == "long" else 0.985),
         0.45, 0.0, "[]", entry_ts_ms + 5 * 60_000, 0, 0, "open"))
    con.commit()


def insert_trade(con, model: str, symbol: str = "BTC", side: str = "long",
                 pnl_net: float = 5.0, entry_ts_ms: int = NOW - 8 * HOUR_MS,
                 exit_ts_ms: int = NOW - 4 * HOUR_MS,
                 exit_reason: str = "tp", funding: float = 0.12,
                 dry: bool = False, data_gap: int = 0,
                 data_gap_min: int = 0) -> None:
    entry_price = 40_008.0
    qty = 1_000.0 / entry_price
    exit_price = entry_price + (pnl_net + 1.0) / qty
    con.execute(
        "INSERT INTO lf_trades (position_id, model, symbol, side, qty,"
        " notional_usd, entry_ts_ms, entry_mid, entry_price, exit_ts_ms,"
        " exit_price, exit_reason, entry_fee_usd, exit_fee_usd, funding_usd,"
        " pnl_gross_usd, pnl_net_usd, missing_candles, data_gap, data_gap_min,"
        " dry, detail_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (1, model, symbol, side, qty, 1_000.0, entry_ts_ms, 40_000.0,
         entry_price, exit_ts_ms, exit_price, exit_reason, 0.45, 0.45,
         funding, pnl_net + 0.9 + funding, pnl_net, 0, data_gap,
         data_gap_min, 1 if dry else 0, "{}"))
    con.commit()


def write_start_gate(path: Path) -> None:
    path.write_text(json.dumps({
        "start_date": "2026-12-18", "amendment_commit": "abc",
        "window_end": "2027-02-07T00:00:00Z"}), encoding="utf-8")


def write_thetas(path: Path) -> None:
    path.write_text(json.dumps({
        "theta1": {"BTC": 0.01, "ETH": 0.012, "SOL": 0.015},
        "theta2": {"BTC": 0.004, "ETH": 0.005, "SOL": 0.006},
    }), encoding="utf-8")


def mk_recorder_with_mid(path: Path, coin: str = "BTC", mid: float = 40_400.0,
                         ts_ms: int = NOW - 5_000) -> None:
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE hl_mids (ts_fetch_ms INTEGER, coin TEXT,"
                " mid REAL, ok INTEGER, cause TEXT)")
    con.execute("INSERT INTO hl_mids VALUES (?,?,?,?,NULL)",
                (ts_ms, coin, mid, 1))
    con.commit()
    con.close()


def seed_three_states(con, ts_ms: int = NOW - 5 * 60_000) -> None:
    for model in ("M1", "M2", "M3", "M4"):
        insert_state(con, model)
        insert_nav(con, model, ts_ms, 10_000.0)


# ── paper.db absent / basic model states ─────────────────────────────────

def test_models_card_without_paper_db_is_error_never_zeros(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path / "absent")
    p = pt.build_liquidatefun_models_payload(NOW)
    assert p["state"] == "error"
    assert "paper.db ausente" in p["state_detail"]
    assert p["rows"] == []
    assert p["badge"] == "EXPERIMENT — sem evidência"


def test_models_card_dry_and_awaiting_are_visible_with_decision_causes(
        tmp_path, monkeypatch):
    (tmp_path / "paper.db").touch()
    paper = tmp_path / "paper.db"
    con = mk_paper_db(paper)
    seed_three_states(con)
    insert_decision(con, "M1", NOW - 4 * 60_000, "long", dry=True,
                    cause="dry_gate")
    insert_decision(con, "M1", NOW - 3 * 60_000, "not_decided", dry=True,
                    cause="stale_snapshot", signal=None, theta=None)
    insert_decision(con, "M1", NOW - 2 * 60_000, "no_entry", dry=False,
                    cause="awaiting_calibration", theta=None)
    con.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    p = pt.build_liquidatefun_models_payload(NOW)
    rows = {r["model"]: r for r in p["rows"]}
    assert rows["M1"]["state"] == "dry"
    assert "à espera de experiment_start.json" in rows["M1"]["state_detail"]
    assert "gate do plano anual" not in rows["M1"]["state_detail"]
    assert rows["M1"]["window_label"] == "janela por fixar"
    assert rows["M1"]["window_end_ms"] is None
    assert rows["M1"]["awaiting_calibration"] is True
    assert rows["M2"]["awaiting_calibration"] is True
    assert rows["M3"]["awaiting_calibration"] is False
    d24 = rows["M1"]["decisions_24h"]
    assert d24["signals"] == 1
    assert d24["entries"] == 0
    assert d24["not_decided"] == 1
    assert d24["causes"]["dry"] == 1
    assert d24["causes"]["stale_snapshot"] == 1
    assert d24["causes"]["awaiting_calibration"] == 1
    assert rows["M1"]["thetas"]["BTC"] is None


def test_models_card_uses_emenda2_window_not_the_90d_clock(tmp_path, monkeypatch):
    paper = tmp_path / "paper.db"
    con = mk_paper_db(paper)
    seed_three_states(con)
    insert_state(con, "M1", first_trade_ts_ms=NOW - 10 * DAY_MS)
    con.close()
    write_start_gate(tmp_path / "experiment_start.json")
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    row = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}["M1"]
    end_ms = ms("2027-02-07T00:00:00Z")
    assert row["window_label"] == "2026-12-18 → 2027-02-07"
    assert row["window_start_ms"] == ms("2026-12-18T00:00:00Z")
    assert row["window_end_ms"] == end_ms
    assert row["readout_ms"] == end_ms
    assert row["clock_total_days"] == 51
    assert row["clock_total_days"] != 90


def test_models_card_exposes_b1_and_b2_benchmark_side_by_side(tmp_path, monkeypatch):
    paper = tmp_path / "paper.db"
    ledger = PaperLedger(db_path=paper)
    seed_three_states(ledger.connect())
    ledger.record_benchmark("M1", NOW, {
        "verdict": "FAIL", "cause": "test", "real_pf": 1.4, "n_indep": 30,
        "b1": {"p99": 1.1, "p95": 0.9, "percentile_of_real": 97.0,
               "n_replicas": 1000},
        "b2": {"p95": 1.5, "p99": 1.8, "percentile_of_real": 82.0,
               "n_replicas": 1000},
    })
    ledger.close()
    write_start_gate(tmp_path / "experiment_start.json")
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    row = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}["M1"]
    bench = row["benchmark"]
    assert bench["real_pf"] == pytest.approx(1.4)
    assert bench["b1"]["p99"] == pytest.approx(1.1)
    assert bench["b1"]["percentile_of_real"] == pytest.approx(97.0)
    assert bench["b2"]["p95"] == pytest.approx(1.5)
    assert bench["b2"]["percentile_of_real"] == pytest.approx(82.0)


def test_benchmark_payload_makes_infinite_pf_browser_safe(tmp_path, monkeypatch):
    paper = tmp_path / "paper.db"
    ledger = PaperLedger(db_path=paper)
    seed_three_states(ledger.connect())
    ledger.record_benchmark("M1", NOW, {
        "verdict": "FAIL", "cause": "control", "real_pf": float("inf"),
        "n_indep": 30,
        "b1": {"p99": 1.1, "p95": 0.9, "percentile_of_real": 100.0,
               "n_replicas": 1000},
        "b2": {"p95": float("inf"), "p99": float("inf"),
               "percentile_of_real": 0.0, "n_replicas": 1000},
    })
    ledger.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    row = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}["M1"]
    assert row["benchmark"]["real_pf"] == "inf"
    assert row["benchmark"]["b2"]["p95"] == "inf"
    json.dumps(row["benchmark"], allow_nan=False)  # strict browser-safe JSON


def test_models_card_running_with_positions_metrics_thetas_and_diagnostics(
        tmp_path, monkeypatch):
    paper = tmp_path / "paper.db"
    con = mk_paper_db(paper)
    seed_three_states(con)
    insert_state(con, "M1", first_trade_ts_ms=NOW - 10 * DAY_MS,
                 nav_peak=10_100.0)
    insert_nav(con, "M1", NOW - 2 * DAY_MS, 10_050.0, realized=50.0, n_closed=1)
    insert_nav(con, "M1", NOW - 5 * 60_000, 10_080.0, realized=80.0, n_closed=2)
    insert_trade(con, "M1", pnl_net=14.0,
                 entry_ts_ms=NOW - 3 * DAY_MS, exit_ts_ms=NOW - 3 * DAY_MS + 2 * HOUR_MS,
                 data_gap=1, data_gap_min=7)
    insert_trade(con, "M1", symbol="ETH", pnl_net=-11.0,
                 entry_ts_ms=NOW - 3 * DAY_MS + 30 * 60_000,
                 exit_ts_ms=NOW - 3 * DAY_MS + 3 * HOUR_MS,
                 exit_reason="sl", funding=-0.02)
    insert_open_position(con, "M1")
    insert_decision(con, "M1", NOW - 5 * 60_000, "long", cause=None)
    con.close()
    write_start_gate(tmp_path / "experiment_start.json")
    write_thetas(tmp_path / "thetas.json")
    mk_recorder_with_mid(tmp_path / "recorder.db")
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    row = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}["M1"]
    assert row["state"] == "running"
    assert row["nav"] == pytest.approx(10_080.0)
    assert row["net"] == pytest.approx(80.0)
    assert row["n_indep"] == 2
    assert row["kill_n"] == 100 and row["min_n"] == 30
    assert row["wr"] == pytest.approx(50.0)
    assert row["pf"] == pytest.approx(14.0 / 11.0)
    assert row["dd_pct"] == pytest.approx(-0.2)
    assert row["dd_limit_pct"] == pytest.approx(-25.0)
    assert row["clock_days"] == pytest.approx(10.0)
    assert row["clock_total_days"] == 51
    assert row["thetas"]["BTC"] == pytest.approx(0.01)
    assert row["thetas"]["ETH"] == pytest.approx(0.012)
    assert row["positions"][0]["symbol"] == "BTC"
    assert row["positions"][0]["side"] == "long"
    assert row["positions"][0]["entry"] == pytest.approx(40_008.0)
    assert row["positions"][0]["mark"] == pytest.approx(40_400.0)
    assert 9.7 < row["positions"][0]["unreal_usd"] < 9.9
    assert row["decisions_24h"]["entries"] == 1
    assert row["diagnostics"]["data_gap"]["trades_with_data_gap"] == 1
    assert row["diagnostics"]["data_gap"]["max_gap_min"] == 7
    assert row["diagnostics"]["clusters"]["clusters"] == 1
    assert row["apy_indicative"] is True and row["apy_n"] == 2


def test_open_position_stale_mark_hides_unreal_instead_of_freezing_it(
        tmp_path, monkeypatch):
    paper = tmp_path / "paper.db"
    con = mk_paper_db(paper)
    seed_three_states(con)
    insert_open_position(con, "M1")
    insert_decision(con, "M1", NOW - 5 * 60_000, "hold", cause=None)
    con.close()
    write_start_gate(tmp_path / "experiment_start.json")
    write_thetas(tmp_path / "thetas.json")
    # older than two full tape cycles (2x300s) = recorder broken
    mk_recorder_with_mid(tmp_path / "recorder.db", ts_ms=NOW - 700_000)
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    row = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}["M1"]
    pos = row["positions"][0]
    assert pos["mark"] == pytest.approx(40_400.0)
    assert pos["mark_fresh"] is False
    assert pos["unreal_usd"] is None
    assert row["open_unreal_usd"] is None


# ── terminal states, Encerradas, details and unified feed ────────────────

def test_kill_model_is_terminal_and_joins_existing_closed_section_payload(
        tmp_path, monkeypatch):
    paper = tmp_path / "paper.db"
    con = mk_paper_db(paper)
    seed_three_states(con)
    insert_state(con, "M2", state="closed", cause="kill_pf:n100_pf0.800",
                 verdict="KILL", nav_peak=10_000.0)
    insert_trade(con, "M2", pnl_net=-8.0, exit_reason="closeout_kill_pf")
    con.close()
    write_start_gate(tmp_path / "experiment_start.json")
    write_thetas(tmp_path / "thetas.json")
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    model_rows = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}
    assert model_rows["M2"]["state"] == "closed"
    assert model_rows["M2"]["verdict"] == "KILL"
    assert model_rows["M2"]["terminal"] is True

    payload = pt.build_strategies_payload(NOW)
    lf_rows = [r for r in payload["rows"] if str(r.get("id", "")).startswith("lf_")]
    assert [r["id"] for r in lf_rows] == ["lf_m2"]
    assert lf_rows[0]["state"] == "closed"
    assert lf_rows[0]["name"] == "LF-M2"
    assert "KILL" in lf_rows[0]["state_detail"]

    detail = pt.build_strategy_detail("lf_m2", NOW)
    assert detail["closed"][0]["reason"] == "closeout_kill_pf"


@pytest.mark.parametrize(
    "raw_state,verdict,expected",
    [("inconclusive", "INCONCLUSIVO", "inconclusive"),
     ("closed", "SEM_KILL", "sem_kill")])
def test_inconclusive_and_sem_kill_are_terminal_and_archived(
        tmp_path, monkeypatch, raw_state, verdict, expected):
    paper = tmp_path / "paper.db"
    con = mk_paper_db(paper)
    seed_three_states(con)
    insert_state(con, "M3", state=raw_state, cause="maturity_90d",
                 verdict=verdict)
    con.close()
    write_start_gate(tmp_path / "experiment_start.json")
    write_thetas(tmp_path / "thetas.json")
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    row = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}["M3"]
    assert row["state"] == expected
    assert row["terminal"] is True
    lf_rows = [r for r in pt.build_strategies_payload(NOW)["rows"]
               if str(r.get("id", "")).startswith("lf_")]
    assert [r["id"] for r in lf_rows] == ["lf_m3"]
    assert lf_rows[0]["state"] == "closed"
    assert verdict in lf_rows[0]["state_detail"]


def test_stale_daemon_write_over_15min_is_explicit(tmp_path, monkeypatch):
    paper = tmp_path / "paper.db"
    con = mk_paper_db(paper)
    insert_state(con, "M1")
    insert_nav(con, "M1", NOW - 20 * 60_000, 10_000.0)
    insert_decision(con, "M1", NOW - 20 * 60_000, "no_entry", cause="no_signal")
    con.close()
    write_start_gate(tmp_path / "experiment_start.json")
    write_thetas(tmp_path / "thetas.json")
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    row = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}["M1"]
    assert row["state"] == "stale"
    assert "20m" in row["state_detail"]


def test_unified_feed_contains_lf_trade_reason_and_funding(tmp_path, monkeypatch):
    paper = tmp_path / "paper.db"
    con = mk_paper_db(paper)
    seed_three_states(con)
    insert_trade(con, "M1", exit_reason="sl", funding=-0.12)
    insert_trade(con, "M1", exit_reason="time", funding=0.99, dry=True,
                 entry_ts_ms=NOW - 2 * HOUR_MS, exit_ts_ms=NOW - HOUR_MS)
    con.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    rows = [t for t in pt.build_trades_feed(now_ms=NOW)
            if str(t.get("strat", "")).startswith("LF-")]
    assert len(rows) == 1
    assert rows[0]["strat"] == "LF-M1"
    assert rows[0]["reason"] == "sl"
    # ledger -0.12 (income) displays income-positive as +0.12
    assert rows[0]["funding_usd"] == pytest.approx(0.12)


# ── recolha corrections: real DB growth + S units ────────────────────────

def _mk_collection_db(path: Path, first_ts: int, last_ts: int) -> None:
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE snapshot_cycles (id INTEGER PRIMARY KEY, ts_fetch_ms INTEGER,"
        " coin TEXT, as_of TEXT, age_s REAL, ok INTEGER, cause TEXT, alerts_json TEXT,"
        " price_last REAL, long_liq_1h_usd REAL, short_liq_1h_usd REAL, oi_all_usd REAL,"
        " oi_hl_usd REAL, funding_pct REAL, accounts_long_pct REAL, depth_bid_usd REAL,"
        " depth_ask_usd REAL)")
    con.execute(
        "CREATE TABLE hl_orders_cycles (id INTEGER PRIMARY KEY, ts_fetch_ms INTEGER,"
        " coin TEXT, as_of TEXT, age_s REAL, ok INTEGER, cause TEXT, alerts_json TEXT,"
        " ref_price REAL, band_pct REAL, buy_triggers_usd REAL, sell_triggers_usd REAL,"
        " resting_bids_usd REAL, resting_asks_usd REAL)")
    con.execute(
        "CREATE TABLE carry_cycles (id INTEGER PRIMARY KEY, ts_fetch_ms INTEGER,"
        " coin TEXT, as_of TEXT, age_s REAL, ok INTEGER, cause TEXT, alerts_json TEXT,"
        " hl_rate_8h_pct REAL, median_others_8h_pct REAL, n_venues INTEGER,"
        " n_excluded INTEGER, excluded_json TEXT)")
    con.execute(
        "CREATE TABLE health_cycles (id INTEGER PRIMARY KEY, ts_fetch_ms INTEGER,"
        " coin TEXT, as_of TEXT, age_s REAL, ok INTEGER, cause TEXT, alerts_json TEXT,"
        " n_feeds INTEGER, n_late INTEGER, worst_feed TEXT, worst_lag_s REAL,"
        " feeds_json TEXT, quota_used_today INTEGER, quota_per_day INTEGER,"
        " access_until TEXT)")
    con.execute(
        "CREATE TABLE signals (id INTEGER PRIMARY KEY, ts_ms INTEGER, coin TEXT,"
        " source TEXT, s1 REAL, s2 REAL, s3 REAL, inputs_json TEXT)")
    for ts in (first_ts, last_ts):
        con.execute(
            "INSERT INTO snapshot_cycles (ts_fetch_ms, coin, as_of, age_s, ok,"
            " cause, alerts_json, oi_hl_usd) VALUES (?,?,?,?,1,NULL,'[]',1e9)",
            (ts, "BTC", "2026-12-18T10:00:00Z", 1.0))
        con.execute(
            "INSERT INTO signals (ts_ms, coin, source, s1, s2, s3)"
            " VALUES (?,?,?,?,?,?)", (ts, "BTC", "snapshot", 0.01, 0.002, 0.006))
    con.commit()
    con.close()


def test_collection_mb_per_day_is_measuring_until_one_hour_of_data(
        tmp_path, monkeypatch):
    first = NOW - 30 * 60_000
    lf_dir = tmp_path / "liquidatefun"
    lf_dir.mkdir()
    _mk_collection_db(lf_dir / "recorder.db", first, NOW)
    monkeypatch.setattr(pt, "_LF_DIR", lf_dir)
    p = pt.build_liquidatefun_payload(NOW + 5 * 60_000)
    assert p["est_mb_per_day"] is None
    assert p["est_mb_per_day_state"] == "a medir"
    assert p["measurement_span_h"] == pytest.approx(35 / 60, abs=0.01)
    assert p["db_size_mb"] is not None and p["db_size_mb"] > 0


def test_collection_mb_per_day_uses_real_db_growth_after_one_hour(
        tmp_path, monkeypatch):
    first = NOW - 2 * HOUR_MS
    lf_dir = tmp_path / "liquidatefun"
    lf_dir.mkdir()
    db_path = lf_dir / "recorder.db"
    _mk_collection_db(db_path, first, NOW)
    monkeypatch.setattr(pt, "_LF_DIR", lf_dir)
    p = pt.build_liquidatefun_payload(NOW + 5 * 60_000)
    size_mb = os.path.getsize(db_path) / 1e6
    elapsed_h = 2 + 5 / 60
    expected = size_mb / (elapsed_h / 24)
    assert p["est_mb_per_day_state"] == "medido"
    assert p["est_mb_per_day"] == pytest.approx(expected, abs=0.02)
    assert p["measurement_span_h"] == pytest.approx(elapsed_h, abs=0.01)
    assert p["db_size_mb"] == pytest.approx(size_mb, abs=0.01)


def test_lf_template_has_models_card_route_experiment_badge_and_s3_units():
    html = (Path(pt.ROOT) / "src/dashboard/templates/index.html").read_text(
        encoding="utf-8")
    assert 'id="lfm-panel"' in html
    assert "Liquidate.Fun · modelos" in html
    assert "EXPERIMENT — sem evidência" in html
    # consolidated polling: the section arrives in the /api/overview
    # bundle — the pin is the bundle consumer key, not the standalone URL
    assert "d.liquidatefun_models" in html
    assert "renderLiquidateFunModels" in html
    assert "B1" in html and "B2" in html
    assert "janela" in html
    assert "relógio" not in html
    assert "pp/8h" in html
    assert "±0.50%" in html  # percent units, coherent with the signals
    assert "theta1" in html and "theta2" in html
    assert "dashboard.css?v=23" in html


def test_liquidatefun_models_endpoint_registered():
    from src.dashboard.web import create_app
    app, _s, _e = create_app({"mode": "paper"})
    client = app.test_client()
    r = client.get("/api/liquidatefun_models")
    assert r.status_code == 200
    body = r.get_json()
    assert "rows" in body
    assert body["badge"] == "EXPERIMENT — sem evidência"


# ── NAV chart + waterfall payload (Phase 3 add-on) ──


def test_nav_payload_series_and_waterfall(tmp_path, monkeypatch):
    paper = tmp_path / "paper.db"
    con = mk_paper_db(paper)
    seed_three_states(con)
    insert_nav(con, "M1", NOW - 3 * HOUR_MS, 10_000.0)
    insert_nav(con, "M1", NOW - 2 * HOUR_MS, 10_010.0)
    insert_nav(con, "M1", NOW - HOUR_MS, 10_005.5)
    insert_trade(con, "M1", pnl_net=5.0, funding=0.12)
    insert_trade(con, "M1", pnl_net=-3.0, funding=-0.05)
    con.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    p = pt.build_liquidatefun_nav_payload(NOW)
    assert p["state"] == "ok"
    series = p["series"]["M1"]
    # seed_three_states already inserted one nav row per model at NOW-5min —
    # the series carries the 3 test rows plus that seeded live edge, in order
    assert [pt_[1] for pt_ in series] == [10_000.0, 10_010.0, 10_005.5, 10_000.0]
    assert series[-1][0] == NOW - 5 * 60_000  # live edge = most recent row
    wf = p["waterfall"]["M1"]
    assert wf["n_trades"] == 2
    # net = 5 - 3 = 2.0; fees = -(0.45+0.45) * 2 trades = -1.8
    assert wf["net"] == pytest.approx(2.0, abs=1e-6)
    assert wf["fees"] == pytest.approx(-1.8, abs=1e-6)
    # funding displayed as signed drag: stored cost 0.12 + (-0.05) = 0.07 → -0.07
    assert wf["funding"] == pytest.approx(-0.07, abs=1e-6)
    # gross = net + fees_cost - funding → consistency: net == gross + fees + funding
    assert wf["gross"] + wf["fees"] + wf["funding"] == pytest.approx(wf["net"], abs=1e-6)


def test_nav_payload_excludes_dry_trades_from_waterfall(tmp_path, monkeypatch):
    paper = tmp_path / "paper.db"
    con = mk_paper_db(paper)
    seed_three_states(con)
    insert_nav(con, "M1", NOW - 2 * HOUR_MS, 10_000.0)
    insert_nav(con, "M1", NOW - HOUR_MS, 10_000.0)
    insert_trade(con, "M1", pnl_net=5.0, dry=False)
    insert_trade(con, "M1", pnl_net=99.0, dry=True)
    con.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    wf = pt.build_liquidatefun_nav_payload(NOW)["waterfall"]["M1"]
    assert wf["n_trades"] == 1
    assert wf["net"] == pytest.approx(5.0, abs=1e-6)


def test_nav_payload_missing_db_is_explicit_error(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path / "absent")
    p = pt.build_liquidatefun_nav_payload(NOW)
    assert p["state"] == "error"
    assert "ausente" in p["state_detail"]
    assert p["series"] == {} and p["waterfall"] == {}


def test_nav_payload_downsamples_and_keeps_live_edge(tmp_path, monkeypatch):
    paper = tmp_path / "paper.db"
    con = mk_paper_db(paper)
    seed_three_states(con)
    for i in range(600):
        insert_nav(con, "M1", NOW - (600 - i) * 60_000, 10_000.0 + i)
    con.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    series = pt.build_liquidatefun_nav_payload(NOW, max_points=100)["series"]["M1"]
    assert len(series) <= 102  # ~100 samples + the forced live-edge point
    # the last point is the most recent row — the chart always ends live
    assert series[-1][1] == pytest.approx(10_000.0 + 599, abs=1e-6)
