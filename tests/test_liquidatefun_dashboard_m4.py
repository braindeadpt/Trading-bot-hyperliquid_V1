"""Liquidate.Fun Phase 5 dashboard tests — M4 agent observability."""
from __future__ import annotations

import json
import sqlite3
import zlib
from datetime import datetime, timezone
from pathlib import Path

import pytest

import src.research.paper_trades as pt
from src.research.liquidatefun.agent import _AGENT_SCHEMA
from src.research.liquidatefun.paper import _SCHEMA

pytestmark = pytest.mark.unit

HOUR_MS = 3_600_000
DAY_MS = 86_400_000


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def day(ms_value: int) -> str:
    return datetime.fromtimestamp(ms_value / 1000, timezone.utc).strftime("%Y-%m-%d")


NOW = ms("2026-12-18T12:00:00Z")


def mk_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.executescript(_SCHEMA)
    con.executescript(_AGENT_SCHEMA)
    con.execute(
        "INSERT OR REPLACE INTO lf_model_state (model,state,cause,since_ms,nav_peak,"
        " first_trade_ts_ms,verdict) VALUES ('M4','running','init',?,10000,NULL,NULL)",
        (NOW - HOUR_MS,))
    con.execute("INSERT INTO lf_nav (ts_ms,model,nav,realized,unrealized,n_closed)"
                " VALUES (?,'M4',10000,0,0,0)", (NOW - 60_000,))
    con.commit()
    return con


def insert_agent_row(con, ts_ms: int, status: str, cause: str | None,
                     actions: dict, cost: float = 0.0,
                     tokens_in: int | None = None, tokens_out: int | None = None,
                     version: str = "v-test") -> None:
    payload = {"input_version": "lf_agent_input_v1", "ts_ms": ts_ms, "coins": {}}
    con.execute(
        "INSERT INTO lf_agent_decisions (ts_ms, cycle_ts_ms, day, agent_version,"
        " input_hash, input_zlib, input_uncompressed_bytes, prompt_sha256, model,"
        " params_json, raw_response_json, reasoning, tokens_in, tokens_out, cost_usd,"
        " latency_ms, final_actions_json, decision_status, cause, created_ts_ms)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts_ms, ts_ms, day(ts_ms), version, "hash",
         zlib.compress(json.dumps(payload).encode()), 100, "promptsha",
         "deepseek-v4.1-flash-1214", "{}", "{}", "reasoning",
         tokens_in, tokens_out, cost, 1200, json.dumps(actions), status, cause,
         ts_ms))
    con.commit()


def action(act="wait", conf=0.4, reason="mixed evidence", cause=None):
    return {"action": act, "confidence": conf, "reason": reason,
            "sl_pct": 1.0, "tp_pct": 1.5, "cause": cause,
            "model_action": act, "model_confidence": conf}


def test_m4_row_exposes_cost_wait_not_decided_confidence_version_and_reasons(
        tmp_path, monkeypatch):
    con = mk_db(tmp_path / "paper.db")
    decided_actions = {
        "BTC": action("long", 0.72, "flow and liquidation positioning align"),
        "ETH": action("wait", 0.42, "funding and flow conflict"),
        "SOL": action("wait", 0.30, "liquidity evidence is insufficient"),
    }
    insert_agent_row(con, NOW - 30 * 60_000, "decided", None,
                     decided_actions, cost=0.00028, tokens_in=1000,
                     tokens_out=500, version="a" * 64)
    fallback = {c: action("wait", 0.0, "wait forced by validation: marin_http_429",
                          "marin_http_429") for c in ("BTC", "ETH", "SOL")}
    insert_agent_row(con, NOW - 15 * 60_000, "not_decided", "marin_http_429",
                     fallback, cost=0.0, version="a" * 64)
    con.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)

    payload = pt.build_liquidatefun_models_payload(NOW)
    rows = {r["model"]: r for r in payload["rows"]}
    assert set(rows) == {"M1", "M2", "M3", "M4", "M5", "M6"}
    agent = rows["M4"]["agent"]
    assert agent["available"] is True
    assert agent["agent_version"] == "a" * 64
    assert agent["agent_version_short"] == "a" * 12
    assert agent["cost_today_usd"] == pytest.approx(0.00028)
    assert agent["cost_total_usd"] == pytest.approx(0.00028)
    assert agent["not_decided_pct"] == pytest.approx(50.0)
    assert agent["wait_pct"] == pytest.approx(66.7)
    assert agent["tokens_in_24h"] == 1000
    assert agent["tokens_out_24h"] == 500
    dist = agent["confidence_distribution"]
    assert dist["n"] == 3  # only real model outputs, never synthetic failure fallbacks
    assert dist["0.6-0.8"] == 1
    # newest row is a transport failure: its synthetic fallback text must not
    # hide the last actual model-written reason
    assert agent["last_reasons"]["BTC"]["reason"] == "flow and liquidation positioning align"
    assert agent["last_reasons"]["ETH"]["action"] == "wait"


def test_m4_agent_block_absent_is_explicit_not_zero_fabricated(tmp_path, monkeypatch):
    con = mk_db(tmp_path / "paper.db")
    con.close()
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    row = {r["model"]: r for r in pt.build_liquidatefun_models_payload(NOW)["rows"]}["M4"]
    assert row["agent"]["available"] is False
    assert row["agent"]["rows_24h"] == 0
    assert row["agent"]["cost_today_usd"] == 0.0
    assert row["theta_unit"] == "llm"


def test_template_renders_m4_agent_fields_and_escapes_llm_reasons():
    html = Path("src/dashboard/templates/index.html").read_text(encoding="utf-8")
    assert "agente</span>" in html
    assert "not_decided" in html
    assert "custo hoje" in html
    assert "últimas razões" in html
    # LLM-provided reason text must reach the DOM only through _lfmEsc.
    assert "const full = x.reason" in html
    assert "_lfmEsc(full)" in html
    assert "_lfmEsc(short)" in html


def test_lf_agent_probe_registered_in_service_freshness():
    from src.research.service_freshness import PROBES
    probe = next(p for p in PROBES if p.service == "lf-agent")
    assert probe.db_relpath == "data/liquidatefun/paper.db"
    assert "lf_agent_decisions" in probe.freshness_sql
    assert probe.threshold_sec == pytest.approx(3600.0)
