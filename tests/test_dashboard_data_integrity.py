"""Data-integrity contracts for the dashboard read layer (PR1).

Covers the defects found in the 2026-12-21 owner audit:
- LF position marking must tolerate the recorder tape cadence (300s),
  not the decision-time freshness threshold (60s).
- LF funding sign must be normalised to the display convention
  (positive = received) — the ledger stores positive = cost.
- UnlockShort rows must expose the full two-leg structure instead of
  showing the hedge notional as if it were the position size.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

import src.research.paper_trades as pt
from tests.test_liquidatefun_dashboard_models import (
    NOW, mk_paper_db, insert_state, insert_nav, insert_open_position,
    insert_trade, write_start_gate, write_thetas, mk_recorder_with_mid,
)

pytestmark = pytest.mark.unit


def _seed_lf(tmp_path: Path, monkeypatch) -> sqlite3.Connection:
    monkeypatch.setattr(pt, "_LF_DIR", tmp_path)
    con = mk_paper_db(tmp_path / "paper.db")
    insert_state(con, "M4")
    insert_nav(con, "M4", NOW - 5 * 60_000, 10_000.0)
    write_start_gate(tmp_path / "experiment_start.json")
    write_thetas(tmp_path / "calibration_thetas.json")
    return con


def test_lf_mark_fresh_within_recorder_cadence(tmp_path, monkeypatch):
    """A 250s-old mid is the freshest the 300s tape can offer — positions
    must be marked with it, not hidden as stale."""
    con = _seed_lf(tmp_path, monkeypatch)
    insert_open_position(con, "M4")
    mk_recorder_with_mid(tmp_path / "recorder.db", ts_ms=NOW - 250_000)
    con.close()
    d = pt._lf_detail_model("M4", NOW)
    assert len(d["open"]) == 1
    assert d["open"][0]["mark_fresh"] is True
    assert d["open"][0]["unreal_usd"] is not None


def test_lf_mark_stale_beyond_two_tape_cycles(tmp_path, monkeypatch):
    """Missing more than two full tape cycles means a broken recorder —
    that is what 'stale' must mean here."""
    con = _seed_lf(tmp_path, monkeypatch)
    insert_open_position(con, "M4")
    mk_recorder_with_mid(tmp_path / "recorder.db", ts_ms=NOW - 650_000)
    con.close()
    d = pt._lf_detail_model("M4", NOW)
    assert d["open"][0]["mark_fresh"] is False
    assert d["open"][0]["unreal_usd"] is None


def test_lf_display_threshold_derived_from_recorder_cadence():
    """The display threshold tracks the prereg-frozen tape cadence — if
    the cadence ever changes, this pin forces a conscious revisit."""
    from src.research.liquidatefun.recorder import MIDS_PERIOD_S
    assert pt._LF_DISPLAY_MARK_STALE_MS == int(2 * MIDS_PERIOD_S * 1000)


def test_lf_funding_displayed_income_positive(tmp_path, monkeypatch):
    """Ledger funding is positive=cost; the dashboard display convention
    is positive=received. Signs must be inverted at the read layer."""
    con = _seed_lf(tmp_path, monkeypatch)
    insert_trade(con, "M4", funding=2.0)   # ledger: cost of $2
    insert_trade(con, "M4", funding=-3.0)  # ledger: income of $3
    con.close()
    d = pt._lf_detail_model("M4", NOW)
    signs = sorted(t["funding_usd"] for t in d["closed"])
    assert signs == [-2.0, 3.0]


# -- unlock two-leg structure -----------------------------------------------

def _mk_unlock_db(tmp_path: Path) -> None:
    con = sqlite3.connect(str(tmp_path / "unlock_shadow.db"))
    con.execute(
        "CREATE TABLE unlock_sims (id INTEGER, kind TEXT, parent_event_id INTEGER,"
        " token TEXT, window_start_ms INTEGER, window_end_ms INTEGER, state TEXT,"
        " beta REAL, hedge_notional_usd REAL, tok_px_in REAL, tok_px_out REAL,"
        " btc_px_in REAL, btc_px_out REAL, tok_slip_in_bps REAL, tok_slip_out_bps REAL,"
        " btc_slip_in_bps REAL, btc_slip_out_bps REAL, slip_unverified INTEGER,"
        " funding_tok_usd REAL, funding_btc_usd REAL, gross_usd REAL, fees_usd REAL,"
        " net_usd REAL, net_bps REAL, priced_in_ms INTEGER, priced_out_ms INTEGER,"
        " review_flag INTEGER, notes TEXT)")
    con.execute(
        "INSERT INTO unlock_sims VALUES (1,'event',1,'STRK',1,2,'closed',"
        " 0.5, 5000.0, 0.05, 0.04, 47000.0, 44000.0, 10,10,4,6,0,"
        " -118.5, -5.4, 725.7, 13.5, 588.2, 588.2, 1000, 2000, 0, NULL)")
    con.execute(
        "INSERT INTO unlock_sims VALUES (2,'event',2,'ARB',1,2,'open',"
        " 0.75, 7500.0, 0.5, NULL, 47000.0, NULL, 10,NULL,4,NULL,0,"
        " 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1000, NULL, 0, NULL)")
    con.commit()
    con.close()


def test_unlock_closed_row_exposes_two_leg_structure(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    _mk_unlock_db(tmp_path)
    d = pt._unlock_detail(NOW)
    row = next(t for t in d["closed"] if t["symbol"] == "STRK")
    # the dominant leg is the token short: $10k notional per the frozen spec
    assert row["notional_usd"] == 10_000.0
    assert row["hedge_notional_usd"] == 5_000.0
    assert row["beta"] == 0.5
    # size in token units — consistent with every other row in the feed
    assert row["size"] == pytest.approx(10_000.0 / 0.05, rel=1e-6)
    # pnl_pct comes from net_bps (vs token notional), no longer null
    assert row["pnl_pct"] == pytest.approx(5.882, rel=1e-3)


def test_unlock_open_row_exposes_structure(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    _mk_unlock_db(tmp_path)
    d = pt._unlock_detail(NOW)
    row = next(t for t in d["open"] if t["symbol"] == "ARB")
    assert row["notional_usd"] == 10_000.0
    assert row["hedge_notional_usd"] == 7_500.0
    assert row["beta"] == 0.75
    assert row["size"] == pytest.approx(10_000.0 / 0.5, rel=1e-6)


# -- rebalance batch grouping (PR2) ------------------------------------------

HOUR = 3_600_000


_RESMOM_DDL = """
CREATE TABLE resmom_meta (k TEXT PRIMARY KEY, v TEXT, ts_ms INTEGER NOT NULL);
CREATE TABLE resmom_rebalances (
    id INTEGER PRIMARY KEY AUTOINCREMENT, week_key_ms INTEGER NOT NULL,
    arm TEXT NOT NULL, created_at_ms INTEGER NOT NULL,
    universe_json TEXT NOT NULL, signals_json TEXT NOT NULL,
    weights_json TEXT NOT NULL, turnover_usd REAL NOT NULL,
    cost_usd REAL NOT NULL, flags_json TEXT, inputs_sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ok', UNIQUE (week_key_ms, arm));
CREATE TABLE resmom_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, rebalance_id INTEGER NOT NULL,
    arm TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
    weight REAL NOT NULL, qty REAL NOT NULL, entry_px REAL NOT NULL,
    entry_ms INTEGER NOT NULL, exit_px REAL, exit_ms INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    funding_usd REAL NOT NULL DEFAULT 0.0, pnl_usd REAL, close_reason TEXT);
CREATE TABLE resmom_nav (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL,
    arm TEXT NOT NULL, nav_usd REAL NOT NULL, gross_usd REAL NOT NULL,
    n_positions INTEGER NOT NULL, dd_pct REAL NOT NULL, legs_json TEXT);
CREATE TABLE resmom_nulls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, week_key_ms INTEGER NOT NULL,
    rebalance_id INTEGER NOT NULL, null_id INTEGER NOT NULL,
    seed TEXT NOT NULL, weights_json TEXT NOT NULL, week_pnl_usd REAL,
    nav_usd REAL NOT NULL, cost_usd REAL NOT NULL DEFAULT 0.0);
CREATE TABLE resmom_marks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL,
    arm TEXT NOT NULL, symbol TEXT NOT NULL, mid REAL NOT NULL);
CREATE TABLE resmom_funding (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL,
    event_ms INTEGER NOT NULL, arm TEXT NOT NULL, symbol TEXT NOT NULL,
    rate REAL NOT NULL, notional_usd REAL NOT NULL, pnl_usd REAL NOT NULL);
CREATE TABLE resmom_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL,
    kind TEXT NOT NULL, ref_id INTEGER, data_json TEXT);
"""


def _mk_resmom_db(tmp_path: Path, rows) -> None:
    """rows: (arm, symbol, exit_ms, pnl_usd, reason)"""
    con = sqlite3.connect(str(tmp_path / "resmom_shadow.db"))
    con.executescript(_RESMOM_DDL)
    for arm, sym, ex, pnl, reason in rows:
        con.execute(
            "INSERT INTO resmom_positions (rebalance_id, arm, symbol, side,"
            " weight, qty, entry_px, entry_ms, exit_px, exit_ms, status,"
            " funding_usd, pnl_usd, close_reason)"
            " VALUES (1,?,?, 'long', 1.0, 100.0, 1.0, ?, 1.1, ?, 'closed',"
            " 0.1, ?, ?)",
            (arm, sym, ex - 86_400_000, ex, pnl, reason))
    con.commit()
    con.close()


def _batch_rows(arm: str, batch_ms: int, n: int, base_pnl: float = 1.0):
    return [(arm, f"ALT{i}", batch_ms + i * 1000, base_pnl + i, "rebalance")
            for i in range(n)]


def test_rebalance_batch_collapses_to_one_grouped_row(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    batch = NOW - 2 * HOUR
    rows = _batch_rows("A", batch, 5)
    _mk_resmom_db(tmp_path, rows)
    feed = pt.build_trades_feed(now_ms=NOW)
    groups = [t for t in feed if t.get("grouped")]
    assert len(groups) == 1
    g = groups[0]
    assert g["n_legs"] == 5
    assert g["pnl_usd"] == pytest.approx(sum(1.0 + i for i in range(5)), rel=1e-6)
    assert g["exit_ms"] == batch + 4_000  # newest leg
    assert len(g["legs"]) == 5
    assert all("symbol" in leg for leg in g["legs"])
    # no individual member row survives in the feed
    members = [t for t in feed if t.get("reason") == "rebalance" and not t.get("grouped")]
    assert members == []


def test_rebalance_batches_do_not_merge_across_arms(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    batch = NOW - 2 * HOUR
    _mk_resmom_db(tmp_path, _batch_rows("A", batch, 4) + _batch_rows("B", batch, 4))
    feed = pt.build_trades_feed(now_ms=NOW)
    groups = [t for t in feed if t.get("grouped")]
    assert len(groups) == 2
    assert {g["strat"] for g in groups} != {""}


def test_small_batches_stay_individual(tmp_path, monkeypatch):
    """Two rows are honest as-is — grouping only pays for real spam."""
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    _mk_resmom_db(tmp_path, _batch_rows("A", NOW - 2 * HOUR, 2))
    feed = pt.build_trades_feed(now_ms=NOW)
    assert [t for t in feed if t.get("grouped")] == []
    assert len([t for t in feed if t.get("reason") == "rebalance"]) == 2


def test_non_rebalance_rows_never_grouped(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    batch = NOW - 2 * HOUR
    rows = [("A", f"ALT{i}", batch + i * 1000, 1.0, "stop_loss") for i in range(5)]
    _mk_resmom_db(tmp_path, rows)
    feed = pt.build_trades_feed(now_ms=NOW)
    assert [t for t in feed if t.get("grouped")] == []


def test_resmom_card_exposes_net_usd_alongside_pct(tmp_path, monkeypatch):
    """The strategies grid mixes net units — ResMom is the only pct card.
    Exposing the usd figure lets the UI show uniform dollar-primary nets."""
    monkeypatch.setattr(pt, "_RESEARCH", tmp_path)
    _mk_resmom_db(tmp_path, [])
    con = sqlite3.connect(str(tmp_path / "resmom_shadow.db"))
    # arm A nav: 10,000 notional -> 9,900 one week apart = -1.0% = -$100
    con.execute("INSERT INTO resmom_nav (ts_ms, arm, nav_usd, gross_usd,"
                " n_positions, dd_pct) VALUES (?, 'A', 10000.0, 0, 0, 0.0)",
                (NOW - 8 * 86_400_000,))
    con.execute("INSERT INTO resmom_nav (ts_ms, arm, nav_usd, gross_usd,"
                " n_positions, dd_pct) VALUES (?, 'A', 9900.0, 0, 1, -1.0)",
                (NOW - 60_000,))
    con.execute("INSERT INTO resmom_positions (rebalance_id, arm, symbol,"
                " side, weight, qty, entry_px, entry_ms, status)"
                " VALUES (1, 'A', 'X', 'long', 1, 1, 1, 1, 'open')")
    con.commit()
    con.close()
    card = pt._resmom_card(NOW)
    assert card["net"] == pytest.approx(-1.0, rel=1e-2)
    assert card["net_unit"] == "pct"
    assert card["net_usd"] == pytest.approx(-100.0, rel=1e-2)


# -- advanced view rendering contracts (PR4) — template pins -----------------

def _template() -> str:
    root = Path(__file__).resolve().parents[1]
    return (root / "src" / "dashboard" / "templates" / "index.html").read_text(
        encoding="utf-8")


def test_negative_values_render_through_signed_helper():
    """The unsigned-negative bug: Math.abs without a minus sign made
    losses indistinguishable from wins in the advanced desk."""
    html = _template()
    assert '"$" + Math.abs(pnl).toFixed(2)' not in html
    assert '"$" + fmtNum(Math.abs(unreal))' not in html
    assert '_fmtNet(unreal, "usd")' in html


def test_decision_feed_rows_carry_dates_not_bare_time():
    html = _template()
    assert '<span class="stream-time">${fmtDate(s.ts)}</span>' in html


def test_eta_after_expiry_is_flagged_not_flat():
    html = _template()
    assert "ETA posterior ao expiry" in html


def test_symbols_display_normalised_in_desk_tables():
    html = _template()
    assert "function fmtSym(sym)" in html
    # fmtSym output is HTML-escaped at render time (stored-XSS sweep) —
    # the pin is on fmtSym being applied in the desk tables, escaped or not
    assert "${escHtml(fmtSym(t.symbol))}" in html
    assert "${escHtml(fmtSym(p.symbol))}" in html


# -- socket resilience contracts (PR5) — template pins -----------------------

def test_engine_monitor_has_rest_fallback_when_socket_down():
    html = _template()
    assert 'authFetch("/api/engine_monitor")' in html


def test_banner_distinguishes_degraded_from_offline():
    """Socket-down with a working REST layer is degraded streaming, not
    frozen data — the old banner lied about the system state."""
    html = _template()
    assert "dados em polling de 5s" in html
    assert "socket desligado, dados congelados" not in html
