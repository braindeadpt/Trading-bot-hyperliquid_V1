"""Card status honesty: ivgate stale/sealed, UnlockShort readout, FundCarry.

Synthetic data only (tmp_path DBs/JSON) - never touches real databases.
Presentation layer: src/research/paper_trades.py.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

import src.research.paper_trades as pt

pytestmark = pytest.mark.unit

DAY = 86_400_000


def _ms(y, m, d) -> int:
    return int(datetime(y, m, d, tzinfo=timezone.utc).timestamp() * 1000)


# -- ivgate ---------------------------------------------------------------

def _mk_research(tmp_path: Path, boards, ts: int) -> None:
    con = sqlite3.connect(str(tmp_path / "hyperliquid.db"))
    con.execute(
        "CREATE TABLE shadow_outcome_scoreboards (id INTEGER PRIMARY KEY,"
        " evaluated_at_ms INTEGER, strategy TEXT, since_ms INTEGER,"
        " until_ms INTEGER, candle_source TEXT, metrics_json TEXT,"
        " disclaimer TEXT)")
    for b in boards:
        con.execute(
            "INSERT INTO shadow_outcome_scoreboards (evaluated_at_ms,"
            " strategy, candle_source, metrics_json, disclaimer)"
            " VALUES (?,?,?,?,?)",
            (ts, b["strategy"], "x", json.dumps(b), ""))
    con.commit()
    con.close()


SEALED_BOARD = {
    "strategy": "VWAPDeviation", "variant": "iv_gate_confirm",
    "n_evaluated": 20, "n_independent": 13,
    "win_rate": 0.0, "net_hypothetical_pnl_pct": 0.0,
    "sealed": True, "confirmation_min_indep": 30,
    "confirmation_expired": False,
}
OPEN_BOARD = {
    "strategy": "VWAPDeviation", "variant": "iv_gate_confirm",
    "n_evaluated": 40, "n_independent": 35,
    "win_rate": 0.4, "net_hypothetical_pnl_pct": -1.5,
}


def test_ivgate_db_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    c = pt._ivgate_card(_ms(2026, 11, 22))
    assert c["state"] == "error"
    assert c["state_detail"] == "sem dados (research DB ausente)"


def test_ivgate_stale_board_is_explicit_with_date(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    _mk_research(tmp_path, [SEALED_BOARD], _ms(2026, 10, 8))
    c = pt._ivgate_card(_ms(2026, 11, 22))
    assert c["state"] == "stale"
    assert "08/10/2026" in c["state_detail"]
    assert c["state_detail"] != "sem sinal"
    assert c["data_ms"] == _ms(2026, 10, 8)


def test_ivgate_sealed_zeros_are_not_reported_as_results(tmp_path, monkeypatch):
    """Bug: sealed boards carry default 0.0 metrics (not computed). The
    card used to show WR 0% / net 0.00% next to n=13."""
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    now = _ms(2026, 11, 22)
    _mk_research(tmp_path, [SEALED_BOARD], now - 3_600_000)
    c = pt._ivgate_card(now)
    assert c["n"] == 13 and c["n_readout"] == 30
    assert c["wr"] is None and c["net"] is None
    assert c["sealed"] is True
    assert c["state"] == "no_signal"
    assert "seladas" in c["state_detail"]


def test_ivgate_fresh_unsealed_board_shows_metrics(tmp_path, monkeypatch):
    """Board without a `sealed` key is NOT sealed (to_dict only emits it
    for confirmation boards); real metrics must show."""
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    now = _ms(2026, 11, 22)
    _mk_research(tmp_path, [OPEN_BOARD], now - 3_600_000)
    c = pt._ivgate_card(now)
    assert c["sealed"] is False
    assert c["n"] == 35 and c["wr"] == 40.0 and c["net"] == -1.5


def test_ivgate_zero_independent_stays_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    now = _ms(2026, 11, 22)
    b = dict(OPEN_BOARD, n_independent=0, n_evaluated=9)
    _mk_research(tmp_path, [b], now - 1000)
    assert pt._ivgate_card(now)["n"] == 0


# -- unlock ---------------------------------------------------------------

def _mk_unlock(tmp_path: Path, closes: list, hb_ms: int) -> None:
    """closes = list of priced_out_ms for closed events (explicit so tests
    can place events on either side of the readout deadline)."""
    con = sqlite3.connect(str(tmp_path / "unlock_shadow.db"))
    con.execute("CREATE TABLE unlock_sims (kind TEXT, state TEXT,"
                " net_usd REAL, gross_usd REAL, priced_out_ms INTEGER)")
    con.execute("CREATE TABLE unlock_snapshots (ts_ms INTEGER)")
    con.execute("INSERT INTO unlock_snapshots VALUES (?)", (hb_ms,))
    for t in closes:
        con.execute("INSERT INTO unlock_sims VALUES ('event','closed',1,1,?)",
                    (t,))
    con.commit()
    con.close()


def test_unlock_constants_match_ledger():
    from src.research import paper_ledger as pl
    row = pl._unlock_row(0)
    assert row["n_readout"] == pt._UNLOCK_N_READOUT
    assert row["readout_ms"] == pt._UNLOCK_READOUT_MS


def test_unlock_before_readout_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    now = _ms(2026, 11, 22)
    _mk_unlock(tmp_path, [], now - 1000)
    c = pt._unlock_card(now)
    assert c["state"] == "no_signal" and "verdict" not in c


def test_unlock_readout_passed_below_min_is_inconclusive(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    now = _ms(2027, 10, 15)
    # 3 events closed BEFORE the deadline -> 3/15 at expiry -> INCONCLUSIVO
    _mk_unlock(tmp_path, [pt._UNLOCK_READOUT_MS - i * DAY - 1
                          for i in range(3)], now - 1000)
    c = pt._unlock_card(now)
    assert c["verdict"] == "INCONCLUSIVO"
    assert c["state"] == "verdict"
    assert "14/10/2027" in c["state_detail"] and "3/15" in c["state_detail"]


def test_unlock_n_reached_does_not_invent_verdict(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    now = _ms(2027, 3, 1)
    _mk_unlock(tmp_path, [now - 1000 - i * DAY for i in range(15)],
               now - 1000)
    c = pt._unlock_card(now)
    assert c["verdict"] == "por registar"
    assert "INCONCLUSIVO" not in c["state_detail"]


def test_unlock_late_close_after_deadline_keeps_inconclusivo(
        tmp_path, monkeypatch):
    """Prereg §6: read at n>=15 OR deadline, whichever FIRST. Once the
    deadline passes with <15 closed, INCONCLUSIVO is final — a 15th close
    after the deadline must not flip it to 'por registar'."""
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    now = _ms(2027, 10, 15)
    closes = [pt._UNLOCK_READOUT_MS - i * DAY - 1 for i in range(14)]
    closes.append(pt._UNLOCK_READOUT_MS + DAY)      # 15th: after deadline
    _mk_unlock(tmp_path, closes, now - 1000)
    c = pt._unlock_card(now)
    assert c["n"] == 15                             # raw count still shown
    assert c["verdict"] == "INCONCLUSIVO"
    assert "14/15" in c["state_detail"]


def test_unlock_15_closed_before_deadline_is_due_after_deadline(
        tmp_path, monkeypatch):
    """The n>=15 trigger fired before the deadline — the readout stays
    'por registar' even when evaluated after the deadline."""
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    now = _ms(2027, 10, 15)
    _mk_unlock(tmp_path, [pt._UNLOCK_READOUT_MS - i * DAY - 1
                          for i in range(15)], now - 1000)
    c = pt._unlock_card(now)
    assert c["verdict"] == "por registar"


# -- FundCarry ------------------------------------------------------------

def test_fundcarry_without_json(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_FUNDCARRY_JSON", tmp_path / "nope.json")
    c = pt._fundcarry_card(0)
    assert c["kind"] == "historical"
    assert c["state"] == "testing"
    assert "a testar" in c["state_detail"]
    assert "não é paper" in c["prereg_state"]


def test_fundcarry_full_json(tmp_path, monkeypatch):
    f = tmp_path / "r.json"
    f.write_text(json.dumps({
        "verdict": "PASS-provisorio: sobrevivencia nao controlada",
        "K": 8, "cum_return": 0.123, "sharpe": 1.25,
        "decomposition_usd": {"net": 1234.5},
        "sign_flip": {"p": 0.04, "n_pos": 6, "K": 8},
        "nulls": {"real_percentile": 97.5},
        "ex_top3": {"pnl_ex_top3_usd": 321.0},
        "max_drawdown": -0.08,
        "weekly": [{"date": "2026-01-05", "pnl_usd": 10.0},
                   {"date": "2026-01-12", "pnl_usd": -4.0}],
    }), encoding="utf-8")
    monkeypatch.setattr(pt, "_FUNDCARRY_JSON", f)
    c = pt._fundcarry_card(0)
    h = c["hist"]
    assert c["state"] == "historical"
    assert c["badge"][1] == "PASS-provisório"
    assert h["verdict"] == "PASS-provisório"
    assert (h["windows_pos"], h["windows_k"]) == (6, 8)
    assert h["signflip_p"] == 0.04 and h["null_percentile"] == 97.5
    assert h["pnl_ex_top3_usd"] == 321.0 and h["sharpe"] == 1.25
    assert c["net"] == 1234.5 and c["net_unit"] == "usd"
    assert [v for _, v in c["equity"]] == [10.0, 6.0]
    assert pt._fundcarry_detail(0)["equity"] == c["equity"]


def test_fundcarry_detail_dd_matches_artifact_max_drawdown(
        tmp_path, monkeypatch):
    """The modal expects a drawdown series in percentage points; its
    minimum must equal the artifact's max_drawdown (compounded weekly
    returns, drop vs peak — the artifact's own convention)."""
    f = tmp_path / "r.json"
    f.write_text(json.dumps({
        "verdict": "KILL (C)", "max_drawdown": -0.24,
        "weekly": [{"date": "2026-01-05", "ret": 0.10, "pnl_usd": 1000.0},
                   {"date": "2026-01-12", "ret": -0.20, "pnl_usd": -2200.0},
                   {"date": "2026-01-19", "ret": -0.05, "pnl_usd": -440.0}],
    }), encoding="utf-8")
    monkeypatch.setattr(pt, "_FUNDCARRY_JSON", f)
    d = pt._fundcarry_detail(0)
    assert d["dd"] != []
    assert [v for _, v in d["dd"]] == [0.0, -20.0, -24.0]
    assert min(v for _, v in d["dd"]) == pytest.approx(-0.24 * 100)


def test_fundcarry_partial_json_shows_none_not_crash(tmp_path, monkeypatch):
    f = tmp_path / "r.json"
    f.write_text(json.dumps({"verdict": "KILL (C)", "cum_return": -0.05}),
                 encoding="utf-8")
    monkeypatch.setattr(pt, "_FUNDCARRY_JSON", f)
    c = pt._fundcarry_card(0)
    assert c["badge"] == ["badge-red", "KILL (C)"]
    assert c["net"] == -5.0 and c["net_unit"] == "pct"
    assert c["hist"]["sharpe"] is None and c["hist"]["signflip_p"] is None
    assert c["equity"] == []


def test_fundcarry_corrupt_json(tmp_path, monkeypatch):
    f = tmp_path / "r.json"
    f.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(pt, "_FUNDCARRY_JSON", f)
    assert pt._fundcarry_card(0)["state"] == "error"


def test_fundcarry_registered_in_payload():
    assert "fundcarry" in pt.STRATEGY_IDS
    assert "fundcarry" in pt._CARDS and "fundcarry" in pt._DETAILS


# -- closed section (template) -------------------------------------------

def test_template_has_generic_closed_section():
    html = (Path(pt.ROOT) / "src/dashboard/templates/index.html").read_text(
        encoding="utf-8")
    assert 'id="closed-fold"' in html and "Encerradas" in html
    # Terminal rows (closed state or historical kind) must leave the active
    # grid; pin the predicate and its use in the grid filter rather than one
    # literal comparison — the mechanism may evolve.
    assert 'r.state === "closed"' in html
    assert "isTerminal" in html
    assert "rows.filter(r => !isTerminal(r))" in html
    assert "jev" not in html.split("function renderClosed")[1].split(
        "function _fmtNet")[0].lower()


# -- Liquidate.Fun · recolha card (Phase 2) --------------------------------

def _mk_lf_db(path: Path, now_ms: int, snapshot_age_ms: int = 60_000,
              access_until: str = "2027-01-09") -> None:
    """Synthetic recorder.db — fresh cycle rows, signals, health."""
    import sqlite3 as sq
    con = sq.connect(str(path))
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
    ts = now_ms - snapshot_age_ms
    for coin in ("BTC", "ETH", "SOL"):
        con.execute(
            "INSERT INTO snapshot_cycles (ts_fetch_ms, coin, as_of, age_s, ok,"
            " cause, alerts_json, oi_hl_usd) VALUES (?,?,?,?,1,NULL,'[]',1e9)",
            (ts, coin, "2026-12-18T13:00:00Z", 5.0))
        con.execute(
            "INSERT INTO signals (ts_ms, coin, source, s1, s2, s3)"
            " VALUES (?,?,?,?,?,?)",
            (ts, coin, "snapshot", -0.02, 0.001, 0.004))
    con.execute(
        "INSERT INTO health_cycles (ts_fetch_ms, coin, as_of, ok, alerts_json,"
        " access_until) VALUES (?,?,?,1,'[]',?)",
        (ts, "", "2026-12-18T13:00:00Z", access_until))
    con.commit()
    con.close()


def test_lf_db_absent_is_error_not_zeros(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path / "nope")
    p = pt.build_liquidatefun_payload(1_766_000_000_000)
    assert p["state"] == "error"
    assert "ausente" in p["state_detail"]
    assert p["endpoints"] == {}  # empty — never fabricated zeros
    assert p["badge"] == "RECOLHA — sem trades"


def test_lf_running_card_full_shape(tmp_path, monkeypatch):
    now = 1_766_000_000_000
    _mk_lf_db(tmp_path / "recorder.db", now)
    (tmp_path / "api_budget.json").write_text(json.dumps({
        "date": "2026-12-18", "total": 100,
        "by_consumer": {"collect": 95, "m5": 5}, "endpoints": {}}))
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    p = pt.build_liquidatefun_payload(now)
    assert p["state"] == "running"
    assert p["budget"]["by_consumer"]["collect"] == 95
    assert p["budget"]["by_consumer"]["m5"] == 5
    # spec Emenda 2.A (owner 2026-12-23): the m6 consumer joined the cap table
    assert p["budget"]["caps"] == {"collect": 850, "m5": 150, "m6": 500}
    assert p["budget"]["total_cap"] == 1500
    snap = p["endpoints"]["snapshot"]
    assert snap["last_ok"] is True
    assert snap["cycles_24h"] == 3
    assert p["signals"]["BTC"]["s1"] == pytest.approx(-0.02)
    assert p["signals"]["BTC"]["s3"] == pytest.approx(0.004)
    assert len(p["signals"]["BTC"]["series"]["s2"]) == 1
    assert p["access_until"] == "2027-01-09"
    assert p["key_warn"] is False
    assert p["est_mb_per_day"] is None
    assert p["est_mb_per_day_state"] == "a medir"


def test_lf_stalled_collection_is_error(tmp_path, monkeypatch):
    now = 1_766_000_000_000
    _mk_lf_db(tmp_path / "recorder.db", now, snapshot_age_ms=30 * 60_000)
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    p = pt.build_liquidatefun_payload(now)
    assert p["state"] == "error"
    assert "parada" in p["state_detail"]


def test_lf_key_expiry_warning_under_7_days(tmp_path, monkeypatch):
    from datetime import datetime, timezone, timedelta
    now = 1_766_000_000_000
    soon = (datetime.fromtimestamp(now / 1000, timezone.utc)
            + timedelta(days=5)).strftime("%Y-%m-%d")
    _mk_lf_db(tmp_path / "recorder.db", now, access_until=soon)
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    p = pt.build_liquidatefun_payload(now)
    assert p["key_warn"] is True
    assert p["key_days_left"] < 7


def test_lf_frontend_hooked_in_template():
    html = (Path(pt.ROOT) / "src/dashboard/templates/index.html").read_text(
        encoding="utf-8")
    assert 'id="lf-panel"' in html
    assert "RECOLHA — sem trades" in html
    # consolidated polling: the section arrives in the /api/overview bundle
    assert "d.liquidatefun_status" in html
    assert "renderLiquidateFun" in html

# -- boros: frozen marks during a data gap (2026-12-18) -------------------

def _mk_boros_db(tmp_path: Path, mark_ts: int, open_trade: bool = True,
                 equity: float = 2018.04) -> None:
    con = sqlite3.connect(str(tmp_path / "boros_shadow.db"))
    con.execute("CREATE TABLE boros_trades (id INTEGER PRIMARY KEY,"
                " state TEXT, asset TEXT, venue_b TEXT, maturity_ms INTEGER,"
                " structure TEXT, direction TEXT, entry_ms INTEGER,"
                " fixed_bruto REAL, net_apy REAL, capital_usd REAL,"
                " costs_usd REAL, prices_json TEXT)")
    con.execute("CREATE TABLE boros_close (id INTEGER PRIMARY KEY,"
                " trade_id INTEGER, ts_ms INTEGER, realized_usd REAL,"
                " realized_apy_cap REAL)")
    con.execute("CREATE TABLE boros_marks (id INTEGER PRIMARY KEY,"
                " trade_id INTEGER, ts_ms INTEGER, equity_pooled REAL)")
    if open_trade:
        con.execute("INSERT INTO boros_trades (id, state, asset)"
                    " VALUES (4, 'open', 'HYPE')")
    con.execute("INSERT INTO boros_marks (trade_id, ts_ms, equity_pooled)"
                " VALUES (4, ?, ?)", (mark_ts, equity))
    con.commit()
    con.close()


def test_boros_stale_marks_hide_frozen_unreal(tmp_path, monkeypatch):
    """The 2026-12-03 API-death gap: a 15-day-old mark is a frozen
    snapshot, not a valuation. The card must drop the number and say
    since when nothing is marked."""
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    last_mark = _ms(2026, 12, 3)
    _mk_boros_db(tmp_path, last_mark, open_trade=True)
    c = pt._boros_card(_ms(2026, 12, 18))
    assert c["state"] == "error"
    assert c["open_unreal_usd"] is None
    assert "sem marcação desde 03/12/2026" in c["state_detail"]


def test_boros_fresh_marks_show_unreal_normally(tmp_path, monkeypatch):
    """After the restart (fresh marks resuming) the normal display comes
    back on its own — no frozen-gap artifact left behind."""
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    now = _ms(2026, 12, 18)
    _mk_boros_db(tmp_path, now - 30 * 60_000, open_trade=True)
    c = pt._boros_card(now)
    assert c["open_unreal_usd"] == pytest.approx(18.04, abs=1e-3)
    assert "sem marcação" not in (c["state_detail"] or "")


def test_boros_stale_marks_no_open_trade_still_notes_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    last_mark = _ms(2026, 12, 3)
    _mk_boros_db(tmp_path, last_mark, open_trade=False)
    c = pt._boros_card(_ms(2026, 12, 18))
    assert "sem marcação desde 03/12/2026" in c["state_detail"]


def _boros_heartbeat(tmp_path: Path, hour_ms: int) -> None:
    con = sqlite3.connect(str(tmp_path / "boros_shadow.db"))
    con.execute("CREATE TABLE boros_meta (key TEXT PRIMARY KEY, value TEXT)")
    con.execute("INSERT INTO boros_meta VALUES ('last_pass_hour', ?)", (str(hour_ms),))
    con.commit()
    con.close()


@pytest.mark.parametrize("open_trade,pass_age_h,state", [
    (False, 1, "no_signal"),  # flat and alive: old marks are not an error
    (False, 3, "error"),      # flat and the daemon stopped passing
    (True, 1, "error"),       # open trade without marks stays an error
])
def test_boros_liveness_when_flat_comes_from_the_hourly_pass(
        tmp_path, monkeypatch, open_trade, pass_age_h, state):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    now = _ms(2027, 1, 2)
    _mk_boros_db(tmp_path, _ms(2026, 12, 25), open_trade=open_trade)
    _boros_heartbeat(tmp_path, now - pass_age_h * 3_600_000)
    c = pt._boros_card(now)
    assert c["state"] == state
    assert ("sem marcação" in c["state_detail"]) is (state == "error")


def test_waiting_text_states_progress_and_hides_once_finished():
    card = {"state": "running", "n": 1, "n_readout": 15}
    for sid in ("carry", "unlock", "boros", "resmom"):
        assert "1 de 15" in pt._waiting_text(sid, card)
    sealed = {"state": "no_signal", "n": 4, "n_readout": 60, "sealed": True}
    assert "até 60 sinais: tem 4" in pt._waiting_text("ivgate", sealed)
    assert pt._waiting_text("ivgate", {**sealed, "sealed": False}) is None
    assert pt._waiting_text("unlock", {**card, "state": "verdict"}) is None
    assert pt._waiting_text("jev", card) is None


def test_boros_unreadable_heartbeat_fails_to_error_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    _mk_boros_db(tmp_path, _ms(2026, 12, 25), open_trade=False)
    _boros_heartbeat(tmp_path, "garbage")
    c = pt._boros_card(_ms(2027, 1, 2))
    assert c["state"] == "error"
    assert "sinal do programa ilegível" in c["state_detail"]
