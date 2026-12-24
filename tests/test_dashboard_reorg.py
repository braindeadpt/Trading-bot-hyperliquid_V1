"""Dashboard reorganization tests — items 2 (LF summary) and 3 (unified
open positions) of the owner spec.

Item 2: the Principal summary shows LF-experiment numbers — PnL today (UTC),
total PnL, open positions and the window day. PnL today is read-only derived
from the lf_nav series (nav now minus the last nav at-or-before UTC
midnight); missing midnight rows are honest nulls, never fabricated zeros.
Item 3: one read-only table aggregates open positions across every ledger —
LF models plus the old engine — labeled per source, with entry, unrealized
PnL and age. Empty is an empty list, not an error.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

import src.research.paper_trades as pt
from src.research.liquidatefun.paper import _SCHEMA

pytestmark = pytest.mark.unit

HOUR_MS = 3_600_000
MINUTE_MS = 60_000
DAY_MS = 86_400_000


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


NOW = ms("2026-12-23T12:00:00Z")
MIDNIGHT = ms("2026-12-23T00:00:00Z")


def mk_paper_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.executescript(_SCHEMA)
    con.commit()
    return con


def insert_state(con, model: str) -> None:
    con.execute(
        "INSERT OR REPLACE INTO lf_model_state (model, state, cause, since_ms,"
        " nav_peak, first_trade_ts_ms, verdict) VALUES (?,?,?,?,?,?,NULL)",
        (model, "running", "a correr", NOW - DAY_MS, 10_000.0, NOW - DAY_MS))
    con.commit()


def insert_nav(con, model: str, ts_ms: int, nav: float) -> None:
    con.execute(
        "INSERT INTO lf_nav (ts_ms, model, nav, realized, unrealized, n_closed)"
        " VALUES (?,?,?,0,0,0)", (ts_ms, model, nav))
    con.commit()


def insert_open_position(con, model: str, symbol: str = "BTC", side: str = "long",
                         entry_ts_ms: int = NOW - 2 * HOUR_MS,
                         mid: float = 40_000.0) -> None:
    fill = mid * 1.0002
    qty = 1_000.0 / fill
    con.execute(
        "INSERT INTO lf_positions (model, symbol, side, qty, notional_usd,"
        " entry_ts_ms, entry_mid, entry_price, sl_price, tp_price,"
        " entry_fee_usd, funding_usd, funding_events_json, last_eval_ts_ms,"
        " missing_candles, max_gap_min, status)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (model, symbol, side, qty, 1_000.0, entry_ts_ms, mid, fill,
         fill * 0.99, fill * 1.015, 0.45, 0.0, "[]", entry_ts_ms, 0, 0, "open"))
    con.commit()


def write_start_gate(path: Path) -> None:
    path.write_text(json.dumps({
        "start_date": "2026-12-11", "amendment_commit": "abc",
        "window_end": "2027-02-07"}), encoding="utf-8")


def mk_mids(path: Path, coins=("BTC", "ETH", "SOL"), px: float = 40_000.0) -> None:
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE hl_mids (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " ts_fetch_ms INTEGER, coin TEXT, mid REAL, ok INTEGER NOT NULL DEFAULT 1,"
        " cause TEXT)")
    for c in coins:
        con.execute("INSERT INTO hl_mids (ts_fetch_ms,coin,mid,ok) VALUES (?,?,?,1)",
                    (NOW - 30_000, c, px))
    con.commit()
    con.close()


def fixture_dir(tmp_path: Path, monkeypatch) -> Path:
    lf = tmp_path / "liquidatefun"
    lf.mkdir(parents=True, exist_ok=True)
    write_start_gate(lf / "experiment_start.json")
    monkeypatch.setattr(pt, "_LF_DIR", lf)
    return lf


# ── item 2 — LF summary in the models payload ─────────────────────────────


def test_summary_pnl_today_from_utc_midnight_nav(tmp_path, monkeypatch):
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    for model in ("M1", "M2"):
        insert_state(con, model)
    # M1: nav 10020 at midnight, 10035 now -> +15 today
    insert_nav(con, "M1", MIDNIGHT - 5 * MINUTE_MS, 10_020.0)
    insert_nav(con, "M1", NOW - MINUTE_MS, 10_035.0)
    # M2: nav 10000 at midnight, 9992 now -> -8 today
    insert_nav(con, "M2", MIDNIGHT - 5 * MINUTE_MS, 10_000.0)
    insert_nav(con, "M2", NOW - MINUTE_MS, 9_992.0)
    con.close()
    payload = pt.build_liquidatefun_models_payload(NOW)
    summary = payload.get("summary")
    assert summary is not None, "summary fragment missing"
    assert summary["pnl_today_usd"] == pytest.approx(15.0 - 8.0, abs=0.01)
    rows = {r["model"]: r for r in payload["rows"]}
    assert rows["M1"]["pnl_today_usd"] == pytest.approx(15.0, abs=0.01)
    assert rows["M2"]["pnl_today_usd"] == pytest.approx(-8.0, abs=0.01)


def test_summary_pnl_today_null_without_midnight_baseline(tmp_path, monkeypatch):
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    insert_state(con, "M1")
    # nav only exists AFTER midnight — no baseline to diff against. The
    # null is only honest when the model actually traded (owner audit item
    # 9: a never-traded model is exactly 0 instead — covered below).
    insert_trade(con, "M1", "BTC", "long", NOW - 2 * HOUR_MS, 10.0)
    insert_nav(con, "M1", NOW - MINUTE_MS, 10_010.0)
    con.close()
    payload = pt.build_liquidatefun_models_payload(NOW)
    rows = {r["model"]: r for r in payload["rows"]}
    assert rows["M1"]["pnl_today_usd"] is None
    # the aggregate must not treat a missing baseline as zero PnL
    assert payload["summary"]["pnl_today_partial"] is True


def test_summary_counts_open_positions_and_window_day(tmp_path, monkeypatch):
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    insert_state(con, "M1")
    insert_state(con, "M2")
    insert_nav(con, "M1", NOW - MINUTE_MS, 10_000.0)
    insert_nav(con, "M2", NOW - MINUTE_MS, 10_000.0)
    insert_open_position(con, "M1", "BTC", "long")
    insert_open_position(con, "M2", "SOL", "short")
    con.close()
    mk_mids(lf / "recorder.db")
    payload = pt.build_liquidatefun_models_payload(NOW)
    summary = payload["summary"]
    assert summary["n_open"] == 2
    # window 2026-12-11 -> 2027-02-07; NOW is 2026-12-23 = day 13
    assert summary["window_day"] == 13
    assert summary["window_total_days"] == 58
    # total pnl = sum of per-model net (nav - 10k), honest even when negative
    assert summary["pnl_total_usd"] == pytest.approx(0.0, abs=0.01)


# ── item 3 — unified open positions payload ───────────────────────────────


def test_open_positions_merges_lf_and_engine(tmp_path, monkeypatch):
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    insert_state(con, "M2")
    insert_nav(con, "M2", NOW - MINUTE_MS, 10_000.0)
    insert_open_position(con, "M2", "BTC", "short", entry_ts_ms=NOW - 90 * MINUTE_MS)
    con.close()
    mk_mids(lf / "recorder.db")
    engine_positions = [{
        "symbol": "ETH", "side": "long", "size": 0.5,
        "entry_price": 2900.0, "unrealized_pnl": -12.5,
        "strategy": "JevJudge", "entry_time": NOW - 45 * MINUTE_MS,
    }]
    payload = pt.build_open_positions_payload(NOW, engine_positions=engine_positions)
    rows = payload["rows"]
    assert len(rows) == 2
    lf_row = next(r for r in rows if r["source"] == "LF-M2")
    assert lf_row["symbol"] == "BTC" and lf_row["side"] == "short"
    assert lf_row["entry"] is not None and lf_row["entry_ms"] == NOW - 90 * MINUTE_MS
    assert lf_row["age_ms"] == 90 * MINUTE_MS
    # mark 40000 vs entry fill 40008 -> short unreal is positive
    assert lf_row["unreal_usd"] is not None and lf_row["unreal_usd"] > 0
    eng_row = next(r for r in rows if r["source"] == "JevJudge")
    assert eng_row["symbol"] == "ETH"
    assert eng_row["unreal_usd"] == pytest.approx(-12.5)
    assert eng_row["age_ms"] == 45 * MINUTE_MS


def test_open_positions_empty_is_empty_not_error(tmp_path, monkeypatch):
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    insert_state(con, "M1")
    insert_nav(con, "M1", NOW - MINUTE_MS, 10_000.0)
    con.close()
    payload = pt.build_open_positions_payload(NOW, engine_positions=[])
    assert payload["rows"] == []
    assert payload.get("error") is None


def test_open_positions_without_paper_db_still_shows_engine(tmp_path, monkeypatch):
    lf = fixture_dir(tmp_path, monkeypatch)  # no paper.db created at all
    engine_positions = [{
        "symbol": "BTC", "side": "long", "size": 0.01,
        "entry_price": 87000.0, "unrealized_pnl": 3.2,
        "strategy": "JevJudge", "entry_time": NOW - 10 * MINUTE_MS,
    }]
    payload = pt.build_open_positions_payload(NOW, engine_positions=engine_positions)
    assert len(payload["rows"]) == 1
    assert payload["rows"][0]["source"] == "JevJudge"


def insert_trade(con, model: str, symbol: str, side: str, exit_ts_ms: int,
                 pnl_net: float) -> None:
    con.execute(
        "INSERT INTO lf_trades (position_id, model, symbol, side, qty,"
        " notional_usd, entry_ts_ms, entry_mid, entry_price, exit_ts_ms,"
        " exit_price, exit_reason, entry_fee_usd, exit_fee_usd, funding_usd,"
        " pnl_gross_usd, pnl_net_usd, dry)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
        (exit_ts_ms, model, symbol, side, 0.025, 1_000.0, exit_ts_ms - HOUR_MS,
         40_000.0, 40_008.0, exit_ts_ms, 40_100.0, "tp", 0.45, 0.45, 0.0,
         pnl_net + 0.9, pnl_net))
    con.commit()


def test_lf_card_exposes_n_closed_and_desc(tmp_path, monkeypatch):
    """Cartão LF tem de expor trades fechadas e uma frase de descrição —
    a vista Principal mostra-os sem entrar em Detalhes."""
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    insert_state(con, "M1")
    insert_trade(con, "M1", "BTC", "long", 1_700_000_000_000, 10.0)
    insert_trade(con, "M1", "ETH", "short", 1_700_000_100_000, -4.0)
    insert_nav(con, "M1", NOW - MINUTE_MS, 10_006.0)
    con.close()
    payload = pt.build_liquidatefun_models_payload(NOW)
    m1 = next(r for r in payload["rows"] if r["model"] == "M1")
    assert m1["n_closed"] == 2
    assert isinstance(m1["desc"], str) and len(m1["desc"]) > 20
    for row in payload["rows"]:
        assert isinstance(row["desc"], str) and len(row["desc"]) > 20


# ── item 5 (audit 2026-12-23) — exact owner-specified card sentences ──────


def test_card_descriptions_are_the_owner_sentences(tmp_path, monkeypatch):
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    insert_state(con, "M1")
    insert_nav(con, "M1", NOW - MINUTE_MS, 10_000.0)
    con.close()
    payload = pt.build_liquidatefun_models_payload(NOW)
    descs = {r["model"]: r["desc"] for r in payload["rows"]}
    assert descs["M1"] == "Segue os stops e targets à espera perto do preço."
    assert descs["M2"] == "Segue o movimento depois de grandes liquidações."
    assert descs["M3"] == "Aproveita diferenças no funding entre bolsas."
    assert descs["M4"] == "IA que decide de 15 em 15 minutos."
    assert descs["M5"] == "IA que cria e testa as próprias estratégias."
    assert descs["M6"] == ("IA que vigia o mercado ao minuto e decide"
                           " de 5 em 5 minutos.")


# ── item 1 (audit 2026-12-23) — positions from EVERY strategy ledger ──────


def _mk_carry_db(path: Path) -> None:
    from src.research.carry_shadow.ledger import _SCHEMA as CARRY_SCHEMA
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.executescript(CARRY_SCHEMA)
    con.execute(
        "INSERT INTO episodes (pair,perp,state,entry_decision_ms,opened_ms,"
        " p0,s0,q,margin,cum_f,realized_pnl,cost_bps)"
        " VALUES ('BTC','BTCUSDT','open',?,?,61000.0,60500.0,1.0,0.6,4.25,1.10,3.0)",
        (NOW - 5 * HOUR_MS, NOW - 5 * HOUR_MS))
    con.commit()
    con.close()


def _mk_unlock_db(path: Path) -> None:
    from src.research.unlock_shadow.ledger import _SCHEMA as UNLOCK_SCHEMA
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.executescript(UNLOCK_SCHEMA)
    con.execute(
        "INSERT INTO unlock_sims (kind,token,state,hedge_notional_usd,"
        " tok_px_in,btc_px_in,beta,window_start_ms,window_end_ms)"
        " VALUES ('event','HYPE','open',2500.0,22.5,61000.0,1.4,?,?)",
        (NOW - 3 * HOUR_MS, NOW + 5 * DAY_MS))
    con.commit()
    con.close()


def _mk_boros_db(path: Path) -> None:
    from src.boros_shadow.ledger import _SCHEMA as BOROS_SCHEMA
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.executescript(BOROS_SCHEMA)
    cur = con.execute(
        "INSERT INTO boros_trades (asset,venue_b,maturity_ms,structure,"
        " direction,state,entry_ms,capital_usd,fixed_bruto,net_apy)"
        " VALUES ('ETH','hyperliquid',?,'perp','long','open',?,2000.0,0.082,0.071)",
        (NOW + 30 * DAY_MS, NOW - 26 * HOUR_MS))
    con.execute(
        "INSERT INTO boros_marks (trade_id,ts_ms,on_schedule,legs_json,yu_json,"
        " equity_pooled,funding_usd) VALUES (?,?,1,'[]','{}',?,0.0)",
        (int(cur.lastrowid), NOW - 10 * MINUTE_MS, 2012.0))
    con.commit()
    con.close()


def _mk_resmom_db(path: Path, n_a: int = 10, n_bin: int = 3) -> None:
    from src.resmom_shadow.ledger import _SCHEMA as RESMOM_SCHEMA
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.executescript(RESMOM_SCHEMA)
    syms = ["DOGE", "AVAX", "LINK", "NEAR", "ARB", "OP", "INJ", "TIA", "SEI", "SUI"]
    for i in range(n_a):
        con.execute(
            "INSERT INTO resmom_positions (rebalance_id,arm,symbol,side,"
            " weight,qty,entry_px,entry_ms,funding_usd,status)"
            " VALUES (1,'A',?,?,?,?,?,?,0.0,'open')",
            (syms[i % len(syms)], "long" if i % 2 == 0 else "short",
             0.1, 100.0 + i, 5.0 + i, NOW - (20 + i) * HOUR_MS))
    for i in range(n_bin):
        con.execute(
            "INSERT INTO resmom_positions (rebalance_id,arm,symbol,side,"
            " weight,qty,entry_px,entry_ms,funding_usd,status)"
            " VALUES (1,'BIN',?,?,?,?,?,?,0.0,'open')",
            (syms[i], "long", 0.1, 50.0, 4.0, NOW - 30 * HOUR_MS))
    con.commit()
    con.close()


def _mk_research_dir(tmp_path: Path, monkeypatch,
                     carry=True, unlock=True, boros=True, resmom=True) -> Path:
    res = tmp_path / "research"
    res.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(pt, "_RESEARCH", res)
    if carry:
        _mk_carry_db(res / "carry_shadow.db")
    if unlock:
        _mk_unlock_db(res / "unlock_shadow.db")
    if boros:
        _mk_boros_db(res / "boros_shadow.db")
    if resmom:
        _mk_resmom_db(res / "resmom_shadow.db")
    return res


def test_positions_include_every_strategy_ledger(tmp_path, monkeypatch):
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    insert_state(con, "M2")
    insert_nav(con, "M2", NOW - MINUTE_MS, 10_000.0)
    insert_open_position(con, "M2", "BTC", "short", entry_ts_ms=NOW - 90 * MINUTE_MS)
    con.close()
    mk_mids(lf / "recorder.db")
    _mk_research_dir(tmp_path, monkeypatch)
    payload = pt.build_open_positions_payload(NOW, engine_positions=[])
    sources = {r["source"] for r in payload["rows"]}
    assert "LF-M2" in sources
    assert "CarryA1" in sources
    assert "UnlockShort" in sources
    assert "Boros" in sources
    assert any(s.startswith("ResMom") for s in sources)
    # no source failed — every ledger exists and is readable
    assert payload["errors"] == []


def test_positions_carry_unlock_boros_row_fields(tmp_path, monkeypatch):
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    insert_state(con, "M1")
    insert_nav(con, "M1", NOW - MINUTE_MS, 10_000.0)
    con.close()
    _mk_research_dir(tmp_path, monkeypatch)
    payload = pt.build_open_positions_payload(NOW, engine_positions=[])
    rows = {r["source"]: r for r in payload["rows"]}
    carry = rows["CarryA1"]
    assert carry["entry"] == pytest.approx(60500.0)
    assert carry["unreal_usd"] == pytest.approx(4.25 + 1.10)
    assert carry["age_ms"] == 5 * HOUR_MS
    unlock = rows["UnlockShort"]
    assert unlock["symbol"] == "HYPE"
    assert unlock["entry"] == pytest.approx(22.5)
    # no mark-to-market in the ledger — honest null, never invented
    assert unlock["unreal_usd"] is None
    boros = rows["Boros"]
    assert boros["symbol"] == "ETH"
    assert boros["unreal_usd"] == pytest.approx(12.0)


def test_positions_resmom_one_aggregate_row_with_legs(tmp_path, monkeypatch):
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    insert_state(con, "M1")
    insert_nav(con, "M1", NOW - MINUTE_MS, 10_000.0)
    con.close()
    _mk_research_dir(tmp_path, monkeypatch)
    payload = pt.build_open_positions_payload(NOW, engine_positions=[])
    resmom_rows = [r for r in payload["rows"] if r["source"].startswith("ResMom")]
    # exactly ONE aggregate row for the registered arm — never 10 rows of spam
    assert len(resmom_rows) == 1
    agg = resmom_rows[0]
    assert agg["source"] == "ResMom·A"
    assert agg["aggregate"] is True
    assert agg["symbol"] == "10 moedas"
    # per-leg detail embedded for expansion: A legs plain, BIN labeled reference
    legs = agg["legs"]
    assert len([l for l in legs if l["arm"] == "A"]) == 10
    bin_legs = [l for l in legs if l["arm"] == "BIN"]
    assert len(bin_legs) == 3
    assert all("ref" in l["arm_label"] for l in bin_legs)
    # aggregate has no single entry price — honest null renders «—»
    assert agg["entry"] is None


def test_positions_missing_ledger_names_the_failed_source(tmp_path, monkeypatch):
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    insert_state(con, "M1")
    insert_nav(con, "M1", NOW - MINUTE_MS, 10_000.0)
    con.close()
    # carry ledger absent — the others present
    _mk_research_dir(tmp_path, monkeypatch, carry=False)
    payload = pt.build_open_positions_payload(NOW, engine_positions=[])
    failed = {e["source"] for e in payload["errors"]}
    assert "CarryA1" in failed
    # and the all-clear flag is false: «sem posições abertas» is only honest
    # when every source was actually read
    assert payload["all_sources_read"] is False


def test_positions_all_read_flag_true_when_everything_present(tmp_path, monkeypatch):
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    insert_state(con, "M1")
    insert_nav(con, "M1", NOW - MINUTE_MS, 10_000.0)
    con.close()
    _mk_research_dir(tmp_path, monkeypatch)
    payload = pt.build_open_positions_payload(NOW, engine_positions=[])
    assert payload["all_sources_read"] is True


# ── item 9 (audit) — a never-traded model counts as 0, not «partial» ──────


def test_pnl_today_never_traded_model_is_zero_not_partial(tmp_path, monkeypatch):
    """A model with no trades and no open positions has nav flat at $10k —
    its PnL today is exactly 0, even without a pre-midnight nav baseline."""
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    for m in ("M1", "M2", "M3", "M4", "M5", "M6"):
        insert_state(con, m)
    # M1: real nav baseline + movement -> positive day
    insert_nav(con, "M1", MIDNIGHT - 5 * MINUTE_MS, 10_000.0)
    insert_nav(con, "M1", NOW - MINUTE_MS, 10_025.0)
    # M2-M6: nav series exists but starts TODAY (no pre-midnight baseline)
    # and the models never traded — flat $10k, honest zero
    for m in ("M2", "M3", "M4", "M5", "M6"):
        insert_nav(con, m, NOW - MINUTE_MS, 10_000.0)
    con.close()
    mk_mids(lf / "recorder.db")
    payload = pt.build_liquidatefun_models_payload(NOW)
    summary = payload["summary"]
    assert summary["pnl_today_usd"] == pytest.approx(25.0, abs=0.01)
    assert summary["pnl_today_partial"] is False


def test_pnl_today_partial_only_when_traded_model_lacks_baseline(tmp_path, monkeypatch):
    """The partial flag survives for the honest case: a model WITH trades
    whose nav series lacks a pre-midnight baseline — its day is unknown."""
    lf = fixture_dir(tmp_path, monkeypatch)
    con = mk_paper_db(lf / "paper.db")
    for m in ("M1", "M2", "M3", "M4", "M5", "M6"):
        insert_state(con, m)
    insert_nav(con, "M1", MIDNIGHT - 5 * MINUTE_MS, 10_000.0)
    insert_nav(con, "M1", NOW - MINUTE_MS, 10_025.0)
    for m in ("M2", "M3", "M4", "M5"):
        insert_nav(con, m, NOW - MINUTE_MS, 10_000.0)
    # M6: traded today but no pre-midnight baseline -> genuinely unknown
    insert_trade(con, "M6", "BTC", "long", NOW - HOUR_MS, 5.0)
    insert_nav(con, "M6", NOW - MINUTE_MS, 10_005.0)
    con.close()
    mk_mids(lf / "recorder.db")
    payload = pt.build_liquidatefun_models_payload(NOW)
    assert payload["summary"]["pnl_today_partial"] is True
