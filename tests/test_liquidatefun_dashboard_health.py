"""LF dashboard diagnostics — owner request 2026-12-27: an alert when a model
stops deciding, costs per model, and M6 split by the decision that opened the
trade. All read-only: nothing here may influence a model."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

import src.research.paper_trades as pt
from src.research.liquidatefun.paper import (
    _SCHEMA, MINUTE_MS, PaperLedger, exit_fill_price)

pytestmark = pytest.mark.unit

NOW = 1_798_286_400_000  # 2026-12-26T12:00:00Z
SLOT = 15 * MINUTE_MS


@pytest.fixture
def con():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(_SCHEMA)
    yield c
    c.close()


def decide(con, ts, coin, decision, cause=None, dry=0, detail=None, model="M4"):
    con.execute(
        "INSERT INTO lf_decisions (ts_ms,model,symbol,decision,dry,cause,detail_json)"
        " VALUES (?,?,?,?,?,?,?)",
        (ts, model, coin, decision, dry, cause, json.dumps(detail or {})))


def rounds(con, coin, decisions, **kw):
    """Oldest first; the last one lands one minute before NOW."""
    n = len(decisions)
    for i, d in enumerate(decisions):
        decide(con, NOW - MINUTE_MS - (n - 1 - i) * SLOT, coin, d, **kw)


def test_streak_reports_coins_rounds_start_and_agent_cause(con):
    detail = {"agent_cause": "input_degraded:BTC:missing_snapshot_open_interest.chg_24h"}
    for coin in ("BTC", "ETH"):
        rounds(con, coin, ["hold"] + ["not_decided"] * 4,
               cause="agent_not_decided", detail=detail)
    out = pt._lf_failing_streak(con, "M4", NOW)
    assert out == {"coins": ["BTC", "ETH"], "rounds": 4,
                   "since_ms": NOW - MINUTE_MS - 3 * SLOT,
                   "cause": detail["agent_cause"]}


@pytest.mark.parametrize("decisions", [
    [],
    ["no_entry"] * 5,
    ["hold", "not_decided", "not_decided"],                       # two rounds
    ["not_decided"] * 6 + ["no_entry"],                           # recovered
    ["not_decided", "not_decided", "hold", "not_decided"],        # not in a row
])
def test_isolated_or_recovered_failures_do_not_alert(con, decisions):
    rounds(con, "BTC", decisions)
    assert pt._lf_failing_streak(con, "M4", NOW) is None


def test_one_failing_coin_is_not_hidden_by_healthy_ones(con):
    rounds(con, "BTC", ["not_decided"] * 4, cause="mid_stale")
    rounds(con, "ETH", ["no_entry"] * 4)
    out = pt._lf_failing_streak(con, "M4", NOW)
    assert out["coins"] == ["BTC"]
    assert out["cause"] == "mid_stale"


def test_many_rounds_in_a_short_time_do_not_alert_until_30_minutes(con):
    for i in range(6):  # 5-minute cadence, 25 minutes
        decide(con, NOW - i * 5 * MINUTE_MS, "BTC", "not_decided", model="M1")
    assert pt._lf_failing_streak(con, "M1", NOW) is None
    decide(con, NOW - 30 * MINUTE_MS, "BTC", "not_decided", model="M1")
    assert pt._lf_failing_streak(con, "M1", NOW)["rounds"] == 7


def test_dry_rows_and_bad_detail_never_break_the_streak(con):
    rounds(con, "BTC", ["not_decided"] * 5, dry=1)
    assert pt._lf_failing_streak(con, "M4", NOW) is None
    rounds(con, "ETH", ["not_decided"] * 3, cause="agent_not_decided")
    con.execute("UPDATE lf_decisions SET detail_json='bad' WHERE symbol='ETH'")
    assert pt._lf_failing_streak(con, "M4", NOW)["cause"] == "agent_not_decided"


def test_unreadable_decisions_are_never_reported_as_healthy(con):
    con.execute("DROP TABLE lf_decisions")
    assert "error" in pt._lf_failing_streak(con, "M4", NOW)


@pytest.mark.parametrize("side", ["long", "short"])
def test_costs_reconstruct_the_mid_to_mid_result(tmp_path, side):
    ledger = PaperLedger(tmp_path / "paper.db")
    ledger.open_position("M1", "BTC", side, NOW, 100.0)
    pos = ledger.get_open_position("M1", "BTC")
    ledger.close_position(pos, NOW + MINUTE_MS, exit_fill_price(102.0, side),
                          "time", 0.25, [], 0)
    trades = ledger.closed_trades("M1")
    ledger.close()
    out = pt._lf_costs(trades)
    move = 2.0 if side == "long" else -2.0
    assert out["before_costs_usd"] == pytest.approx(float(trades[0]["qty"]) * move, abs=1e-5)
    assert out["funding_usd"] == pytest.approx(-0.25)
    assert out["slippage_usd"] > 0 and out["fees_usd"] > 0
    assert out["net_usd"] == pytest.approx(
        out["before_costs_usd"] - out["slippage_usd"] - out["fees_usd"]
        + out["funding_usd"], abs=1e-5)
    assert out["costs_per_trade_usd"] == pytest.approx(out["costs_usd"])


def test_costs_are_absent_without_trades():
    assert pt._lf_costs([]) is None


def test_m6_split_uses_the_exact_position_id(con, tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    (tmp_path / "m6").mkdir()
    m6 = sqlite3.connect(tmp_path / "m6" / "m6.db")
    m6.execute("CREATE TABLE lf_m6_decisions (ts_ms INTEGER, kind TEXT)")
    # an event decision one second after a regular one: proximity would mix them
    m6.executemany("INSERT INTO lf_m6_decisions VALUES (?,?)",
                   [(NOW, "regular"), (NOW + 1000, "event")])
    m6.commit()
    m6.close()
    for ts, coin, pid in ((NOW, "BTC", 1), (NOW + 1000, "ETH", 2)):
        decide(con, ts, coin, "long", model="M6",
               detail={"execution": {"status": "opened", "position_id": pid}})
    decide(con, NOW, "SOL", "short", model="M6", detail={"execution": None})
    out = pt._lf_m6_by_origin(con, [
        {"position_id": 1, "pnl_net_usd": -2.0},
        {"position_id": 2, "pnl_net_usd": 5.0},
        {"position_id": 99, "pnl_net_usd": 1.0}])
    assert (out["regular"]["n"], out["regular"]["net_usd"]) == (1, -2.0)
    assert (out["event"]["n"], out["event"]["net_usd"]) == (1, 5.0)
    assert out["unknown"]["n"] == 1


def test_m6_split_is_absent_without_m6_db(con, tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    assert pt._lf_m6_by_origin(con, []) is None


def test_m6_split_names_a_read_error(con, tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    (tmp_path / "m6").mkdir()
    sqlite3.connect(tmp_path / "m6" / "m6.db").close()  # table missing
    assert "error" in pt._lf_m6_by_origin(con, [{"position_id": 1, "pnl_net_usd": 1.0}])


def test_payload_carries_the_new_fields(tmp_path, monkeypatch):
    c = sqlite3.connect(tmp_path / "paper.db")
    c.executescript(_SCHEMA)
    rounds(c, "BTC", ["not_decided"] * 3, cause="mid_stale")
    c.commit()
    c.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    rows = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}
    assert rows["M4"]["failing"]["coins"] == ["BTC"]
    assert rows["M1"]["failing"] is None
    assert rows["M4"]["costs"] is None
    assert rows["M6"]["m6"]["by_origin"] is None


def test_template_surfaces_the_alert_costs_and_split():
    html = (Path(pt.__file__).resolve().parents[1]
            / "dashboard" / "templates" / "index.html").read_text(encoding="utf-8")
    assert "items.push(...window._lfModelAlerts)" in html
    assert "co.costs_per_trade_usd" in html
    assert "m6.by_origin" in html
