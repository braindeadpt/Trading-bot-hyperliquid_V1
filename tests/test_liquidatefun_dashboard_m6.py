"""Liquidate.Fun M6 dashboard tests — owner-required card contents:
latest decision, reason, what the agent is waiting for, events of the day
and cost. m6.db absent/partial degrades, never fabricates."""
from __future__ import annotations

import json
import sqlite3
import zlib
from datetime import datetime, timezone
from pathlib import Path

import pytest

import src.research.paper_trades as pt
from src.research.liquidatefun.paper import _SCHEMA

pytestmark = pytest.mark.unit

HOUR_MS = 3_600_000
MINUTE_MS = 60_000


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


NOW = ms("2026-12-23T12:00:00Z")


def mk_paper_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.executescript(_SCHEMA)
    con.execute(
        "INSERT OR REPLACE INTO lf_model_state (model,state,cause,since_ms,nav_peak,"
        " first_trade_ts_ms,verdict) VALUES ('M6','running','init',?,10000,NULL,NULL)",
        (NOW - HOUR_MS,))
    con.execute("INSERT INTO lf_nav (ts_ms,model,nav,realized,unrealized,n_closed)"
                " VALUES (?,'M6',10000,0,0,0)", (NOW - 60_000,))
    con.commit()
    return con


def mk_m6_db(path: Path):
    from src.research.liquidatefun.m6.store import M6Store
    path.parent.mkdir(parents=True, exist_ok=True)
    return M6Store(path)


def insert_decision(store, ts_ms: int, kind: str = "regular",
                    cost: float = 0.001, status: str = "decided",
                    actions: dict | None = None) -> int:
    if actions is None:
        actions = {
            "BTC": {"action": "long", "confidence": 0.71,
                    "reason": "liquidation flush absorbing into bid support",
                    "watching_for": "whether the flush exhausts below 95k",
                    "invalidation": "price closes a minute below 94.8k"},
            "ETH": {"action": "wait", "confidence": 0.4,
                    "reason": "no event edge", "watching_for": "oi expansion",
                    "invalidation": ""},
            "SOL": {"action": "wait", "confidence": 0.3,
                    "reason": "quiet tape", "watching_for": "", "invalidation": ""},
        }
    return store.insert_decision(
        ts_ms=ts_ms, kind=kind, decision_key=f"{kind}:{ts_ms}",
        day=datetime.fromtimestamp(ts_ms / 1000, timezone.utc).strftime("%Y-%m-%d"),
        agent_version="v-test", input_hash="h",
        input_payload={"input_version": "lf_m6_input_v1"},
        raw_response={}, final_actions=actions, decision_status=status,
        cost_usd=cost, call_attempted=1, data_ts_ms=ts_ms - 40_000,
        execution={"BTC": {"status": "opened"}}, reasoning="r")


def test_m6_card_shows_decision_reason_watching_events_and_cost(tmp_path, monkeypatch):
    con = mk_paper_db(tmp_path / "paper.db")
    con.close()
    store = mk_m6_db(tmp_path / "m6" / "m6.db")
    insert_decision(store, NOW - 2 * HOUR_MS, cost=0.0005)
    latest_id = insert_decision(store, NOW - 10 * MINUTE_MS, cost=0.0007)
    ev1 = store.insert_event(NOW - 30 * MINUTE_MS, "BTC", "volume_p999",
                             {"volume_5m": 900.0}, status="triggered")
    store.update_event_status(ev1, "called", decision_id=latest_id)
    ev2 = store.insert_event(NOW - 20 * MINUTE_MS, "ETH", "liq_p999",
                             {"liquidations_5m_usd": 5000.0}, status="triggered")
    store.update_event_status(ev2, "suppressed", cause="cost_cap")
    store.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    rows = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}
    assert "M6" in rows
    m6 = rows["M6"]["m6"]
    assert m6["available"] is True
    dec = m6["latest_decision"]
    assert dec is not None
    assert dec["ts_ms"] == NOW - 10 * MINUTE_MS
    assert dec["kind"] == "regular"
    assert dec["actions"]["BTC"]["action"] == "long"
    assert "flush" in dec["actions"]["BTC"]["reason"]
    assert "exhausts" in dec["actions"]["BTC"]["watching_for"]
    assert dec["actions"]["BTC"]["invalidation"]
    # events of the day: both rows, newest first, status visible
    assert m6["events_today"]["count"] == 2
    assert m6["events_today"]["n_called"] == 1
    assert m6["events_today"]["n_suppressed"] == 1
    items = m6["events_today"]["items"]
    assert items[0]["coin"] == "ETH"
    assert items[0]["status"] == "suppressed"
    assert items[0]["cause"] == "cost_cap"
    assert items[1]["coin"] == "BTC"
    # cost accounting: today and total with the cap visible
    assert m6["cost_today_usd"] == pytest.approx(0.0012)
    assert m6["cost_total_usd"] == pytest.approx(0.0012)
    assert m6["cost_cap_usd"] == pytest.approx(0.50)


def test_m6_card_absent_db_degrades_never_fabricates(tmp_path, monkeypatch):
    con = mk_paper_db(tmp_path / "paper.db")
    con.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    rows = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}
    m6 = rows["M6"]["m6"]
    assert m6["available"] is False
    assert m6["latest_decision"] is None
    assert m6["events_today"]["count"] == 0
    assert m6["cost_today_usd"] == 0.0


def test_m6_card_benchmark_verdict_when_present(tmp_path, monkeypatch):
    con = mk_paper_db(tmp_path / "paper.db")
    con.close()
    store = mk_m6_db(tmp_path / "m6" / "m6.db")
    store.meta_set("final_benchmark", json.dumps(
        {"verdict": "SEM_KILL", "real_pf": 1.12, "p99": 1.05, "p95": 0.9,
         "percentile_of_real": 88.0, "n_replicas": 500, "n_indep": 40,
         "b1": {}, "b2": {}}))
    store.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    rows = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}
    m6 = rows["M6"]["m6"]
    assert m6["benchmark"]["verdict"] == "SEM_KILL"
    assert m6["benchmark"]["percentile_of_real"] == pytest.approx(88.0)


def test_m6_events_count_not_capped_at_40(tmp_path, monkeypatch):
    """PR #62 owner audit point 7 — the day's event count must reflect ALL
    events of the day, not just the 40 rows fetched for display."""
    con = mk_paper_db(tmp_path / "paper.db")
    con.close()
    store = mk_m6_db(tmp_path / "m6" / "m6.db")
    for i in range(45):
        store.insert_event(NOW - (i + 1) * MINUTE_MS, "BTC", "volume_p999",
                           {"volume_5m": 900.0}, status="triggered")
    store.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    rows = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}
    m6 = rows["M6"]["m6"]
    assert m6["events_today"]["count"] == 45
    assert m6["events_today"]["n_triggered"] == 45
    # the display items may stay capped — the count may not
    assert len(m6["events_today"]["items"]) <= 40


def test_m6_cost_cap_fallback_is_050(tmp_path, monkeypatch):
    """PR #62 owner audit point 7 — when the store import fails the panel's
    fallback cap must still be the real 0.50 USD/day, never the stale 0.05."""
    import sys
    con = mk_paper_db(tmp_path / "paper.db")
    con.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    monkeypatch.setitem(sys.modules, "src.research.liquidatefun.m6.store", None)
    rows = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}
    m6 = rows["M6"]["m6"]
    assert m6["cost_cap_usd"] == pytest.approx(0.50)
