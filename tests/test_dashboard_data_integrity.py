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
