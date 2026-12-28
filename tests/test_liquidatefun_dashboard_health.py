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


# -- decision rhythm: NAV writes are not proof that a model still decides ----

def make_m6_db(tmp_path, monkeypatch, rows):
    """rows: (ts_ms, kind, execution)."""
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    (tmp_path / "m6").mkdir()
    m6 = sqlite3.connect(tmp_path / "m6" / "m6.db")
    m6.execute("CREATE TABLE lf_m6_decisions (id INTEGER PRIMARY KEY, ts_ms INTEGER,"
               " day TEXT, kind TEXT, execution_json TEXT, final_actions_json TEXT,"
               " decision_status TEXT, cause TEXT, cost_usd REAL, data_ts_ms INTEGER)")
    m6.executemany("INSERT INTO lf_m6_decisions (ts_ms, kind, execution_json)"
                   " VALUES (?,?,?)", [
        (ts, kind, ex if ex is None or isinstance(ex, str) else json.dumps(ex))
        for ts, kind, ex in rows])
    m6.commit()
    m6.close()


def m6_gap(con):
    return pt._lf_decision_gap(con, "M6", NOW, 5, None)


def test_m6_events_do_not_hide_a_stopped_periodic_loop(con, tmp_path, monkeypatch):
    last = NOW - 60 * MINUTE_MS
    make_m6_db(tmp_path, monkeypatch, [
        (last, "regular", None), (NOW - MINUTE_MS, "event", None)])
    decide(con, NOW - MINUTE_MS, "BTC", "no_entry", model="M6")
    assert m6_gap(con) == {"since_ms": last, "cadence_min": 5}


def test_m6_recovers_with_the_next_periodic_round(con, tmp_path, monkeypatch):
    make_m6_db(tmp_path, monkeypatch, [
        (NOW - 90 * MINUTE_MS, "regular", None), (NOW - 4 * MINUTE_MS, "regular", None)])
    assert m6_gap(con) is None


@pytest.mark.parametrize("cadence,age_min,alerts", [
    (5, 30, False), (5, 31, True),
    (15, 30, False), (15, 38, True),       # one missed M4 round is normal
    (60, 61, False), (60, 151, True),      # hourly M3/M5
    (None, 9999, False),                   # M5 without an active spec
])
def test_tolerance_follows_each_models_cadence(con, cadence, age_min, alerts):
    decide(con, NOW - age_min * MINUTE_MS, "BTC", "no_entry", model="M3")
    assert (pt._lf_decision_gap(con, "M3", NOW, cadence, None) is not None) is alerts


def test_new_model_is_measured_from_its_start(con):
    assert pt._lf_decision_gap(con, "M1", NOW, 5, NOW - 10 * MINUTE_MS) is None
    assert pt._lf_decision_gap(con, "M1", NOW, 5, NOW - 40 * MINUTE_MS) is not None


@pytest.fixture
def live_card(tmp_path, monkeypatch):
    """Full payload: running M6 with fresh NAV and a stopped decision loop."""
    make_m6_db(tmp_path, monkeypatch, [(NOW - 60 * MINUTE_MS, "regular", None)])
    monkeypatch.setattr("src.research.liquidatefun.m6.engine.m6_started",
                        lambda *a, **k: True)
    monkeypatch.setattr("src.research.liquidatefun.models.experiment_started",
                        lambda *a, **k: True)

    def build(state="running", model="M6", age_ms=10 * SLOT):
        c = sqlite3.connect(tmp_path / "paper.db")
        c.executescript(_SCHEMA)
        c.execute("INSERT OR REPLACE INTO lf_model_state (model,state,cause,since_ms,"
                  "nav_peak) VALUES (?,?,'init',?,10000)", (model, state, NOW - age_ms))
        c.execute("INSERT INTO lf_nav (ts_ms,model,nav,realized,unrealized,n_closed)"
                  " VALUES (?,?,10000,0,0,0)", (NOW - MINUTE_MS, model))
        c.commit()
        c.close()
        return {r["model"]: r for r in
                pt.build_liquidatefun_models_payload(NOW)["rows"]}[model]
    return build


def test_m6_with_fresh_nav_and_last_round_60_minutes_ago_alerts(live_card):
    row = live_card()
    assert row["state"] == "running"  # general activity looks healthy
    assert row["decision_gap"]["since_ms"] == NOW - 60 * MINUTE_MS


@pytest.mark.parametrize("state", ["maturing", "closing", "closed"])
def test_no_rhythm_alert_when_rounds_are_not_due(live_card, state):
    assert live_card(state)["decision_gap"] is None


@pytest.mark.parametrize("model", ["M5", "M6"])
@pytest.mark.parametrize("damage", ["missing", "unreadable"])
def test_unavailable_model_database_alerts_despite_fresh_nav(
        live_card, tmp_path, model, damage):
    own = tmp_path / model.lower() / f"{model.lower()}.db"
    own.parent.mkdir(exist_ok=True)
    own.unlink(missing_ok=True)
    if damage == "unreadable":
        own.write_bytes(b"not a database" * 100)
    row = live_card(model=model)
    assert row["state"] == "running"
    assert row["decision_gap"] == {"error": f"{model.lower()}.db indisponível"}


@pytest.mark.parametrize("model", ["M5", "M6"])
def test_missing_database_is_tolerated_right_after_the_start(live_card, tmp_path, model):
    (tmp_path / "m6" / "m6.db").unlink()
    assert live_card(model=model, age_ms=10 * MINUTE_MS)["decision_gap"] is None


# -- exploratory splits: every group must add up to the ledger --------------

def trade(position_id, net, side="long", symbol="BTC", ts=NOW):
    return {"position_id": position_id, "symbol": symbol, "side": side, "qty": 10.0,
            "entry_ts_ms": ts, "entry_mid": 100.0, "entry_price": 100.02,
            "exit_price": 101.0, "entry_fee_usd": 0.45, "exit_fee_usd": 0.45,
            "funding_usd": 0.0, "pnl_net_usd": net}


def assert_reconciles(groups, trades):
    assert sum(g["n"] for g in groups) == len(trades)
    assert sum(g["net_usd"] or 0 for g in groups) == pytest.approx(
        sum(t["pnl_net_usd"] for t in trades))


def test_m6_split_joins_on_position_id_not_time(tmp_path, monkeypatch):
    op = lambda pid: {"status": "opened", "position_id": pid}  # noqa: E731
    make_m6_db(tmp_path, monkeypatch, [
        # same instant, different kinds
        (NOW, "regular", {"BTC": op(1), "ETH": op(2), "SOL": {"status": "none"}, "_meta": {}}),
        (NOW, "event", {"BTC": op(3)}),
        # unusable evidence
        (NOW, "event", None), (NOW, "event", "position_id not json"),
        (NOW, "event", {"BTC": {"status": "opened", "position_id": None}}),
        (NOW, "event", {"BTC": {"status": "blocked", "position_id": 4}}),
        # one position claimed by both kinds
        (NOW, "regular", {"BTC": op(5)}), (NOW, "event", {"BTC": op(5)}),
    ])
    trades = [trade(1, -2.0), trade(2, -1.0), trade(3, 5.0), trade(4, 1.0),
              trade(5, 1.0), trade(99, 1.0)]
    out = pt._lf_m6_by_origin(trades)
    assert (out["regular"]["n"], out["regular"]["net_usd"]) == (2, -3.0)
    assert (out["event"]["n"], out["event"]["net_usd"]) == (1, 5.0)
    assert out["unknown"]["n"] == 3
    assert_reconciles(out.values(), trades)


def test_m6_split_is_absent_without_m6_db(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    assert pt._lf_m6_by_origin([]) is None
    assert "error" in pt._lf_m6_by_origin([trade(1, 1.0)])  # trades need a source


def test_m6_split_names_a_read_error(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    (tmp_path / "m6").mkdir()
    sqlite3.connect(tmp_path / "m6" / "m6.db").close()  # table missing
    assert "error" in pt._lf_m6_by_origin([trade(1, 1.0)])


def test_group_stats_are_null_when_empty():
    out = pt._lf_group_stats([])
    assert out["n"] == 0
    assert all(v is None for k, v in out.items() if k != "n")


@pytest.mark.parametrize("funding_paid", [0.30, -0.30, 0.0])
def test_group_columns_add_up_to_net_with_funding(funding_paid):
    t = trade(1, 9.80 - 0.90 - funding_paid)  # price move after slippage - fees
    t["funding_usd"] = funding_paid           # ledger: positive = paid
    out = pt._lf_group_stats([t])
    assert out["funding_usd"] == pytest.approx(-funding_paid)
    assert out["before_costs_usd"] - out["costs_usd"] + out["funding_usd"] == (
        pytest.approx(out["net_usd"], abs=1e-5))


def test_m1_intensity_uses_the_signal_recorded_at_entry(con):
    def signal(ts, ratio, side="long", cause=None):
        con.execute("INSERT INTO lf_decisions (ts_ms,model,symbol,decision,signal,"
                    "theta,dry,cause) VALUES (?,'M1','BTC',?,?,0.01,0,?)",
                    (ts, side, None if ratio is None else ratio * 0.01, cause))
    for k, args in enumerate([(1.2,), (-1.7, "short"), (2.0,), (None,),
                              (3.0, "long", "position_exists")]):
        signal(NOW + k, *args)
    trades = [trade(1, 1.0, ts=NOW), trade(2, 2.0, "short", ts=NOW + 1),
              trade(3, 3.0, ts=NOW + 2), trade(4, 4.0, ts=NOW + 3),
              trade(5, 5.0, ts=NOW + 4),              # signal that opened nothing
              trade(6, 6.0, "short", ts=NOW + 2)]     # other side
    out = pt._lf_m1_by_intensity(con, trades)
    assert out["1x_1.5x"]["all"]["net_usd"] == 1.0
    assert out["1.5x_2x"]["short"]["net_usd"] == 2.0
    assert out["1.5x_2x"]["long"]["n"] == 0
    assert out["2x_plus"]["all"]["net_usd"] == 3.0
    assert out["unknown"]["all"]["n"] == 3
    assert_reconciles([g["all"] for g in out.values()], trades)
    assert_reconciles([g[s] for g in out.values() for s in ("long", "short")], trades)


def test_m4_direction_counts_decisions_and_reconciles_sides(con):
    rounds(con, "BTC", ["short", "hold", "no_entry", "not_decided"])
    trades = [trade(1, -2.0, "short"), trade(2, 1.0, "short", "ETH"), trade(3, 4.0)]
    out = pt._lf_m4_direction(con, trades, [{"side": "short"}])
    assert out["decisions"]["short"] == {"n": 1, "pct": 25.0}
    assert out["decisions"]["long"] == {"n": 0, "pct": 0.0}
    short = out["sides"]["short"]
    assert (short["n"], short["n_open"], short["n_opened"]) == (2, 1, 3)
    assert_reconciles(out["sides"].values(), trades)
    assert_reconciles(short["by_symbol"].values(), trades[:2])


def test_m4_direction_without_history(con):
    out = pt._lf_m4_direction(con, [], [])
    assert out["decisions"]["short"] == {"n": 0, "pct": None}
    assert out["sides"]["long"]["net_usd"] is None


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
    assert "r.decision_gap" in html
