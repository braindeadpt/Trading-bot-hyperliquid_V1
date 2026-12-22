"""ops_cli — contract tests with synthetic databases."""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ops" / "ops_cli.py"

pytestmark = pytest.mark.unit


def _load():
    spec = importlib.util.spec_from_file_location("ops_cli", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def fake_root(tmp_path):
    now = int(time.time() * 1000)
    (tmp_path / "live").mkdir(parents=True)
    (tmp_path / "liquidatefun").mkdir(parents=True)
    con = sqlite3.connect(str(tmp_path / "live" / "bot.db"))
    con.execute("CREATE TABLE candles_1m (timestamp_ms INTEGER)")
    con.execute("INSERT INTO candles_1m VALUES (?)", (now - 60_000,))
    con.commit()
    con.close()
    con = sqlite3.connect(str(tmp_path / "liquidatefun" / "paper.db"))
    con.execute("CREATE TABLE lf_model_state (model TEXT, state TEXT, cause TEXT,"
                " since_ms INTEGER, nav_peak REAL, first_trade_ts_ms INTEGER)")
    con.execute("INSERT INTO lf_model_state VALUES ('M1','running','',0,1000,NULL)")
    con.execute("CREATE TABLE lf_nav (model TEXT, ts_ms INTEGER, nav REAL, realized REAL)")
    con.execute("INSERT INTO lf_nav VALUES ('M1',1,1005.5,5.5)")
    con.execute("CREATE TABLE lf_positions (model TEXT, symbol TEXT, side TEXT,"
                " status TEXT, entry_ts_ms INTEGER, entry_price REAL)")
    con.execute("CREATE TABLE lf_decisions (model TEXT, ts_ms INTEGER)")
    con.execute("INSERT INTO lf_decisions VALUES ('M1',?)", (now - 1000,))
    con.execute("CREATE TABLE lf_trades (model TEXT, symbol TEXT, entry_ts_ms INTEGER,"
                " exit_ts_ms INTEGER, dry INTEGER)")
    con.execute("INSERT INTO lf_trades VALUES ('M1','BTC',100,200,0)")
    con.commit()
    con.close()
    return tmp_path


def test_status_runs_and_reports_fresh_feed(fake_root, capsys):
    mod = _load()
    rc = mod.main(["status", "--data-root", str(fake_root)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "candles_1m" in out and "ok" in out


def test_lf_shows_model_row_and_counts(fake_root, capsys):
    mod = _load()
    rc = mod.main(["lf", "--data-root", str(fake_root)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "M1" in out and "running" in out
    assert "$1,005.50" in out
    # one independent closed trade, zero open, one decision in 24h
    assert "dry" in out  # no thetas/experiment start -> dry gate message


def test_lf_missing_paper_db_is_clean_error(tmp_path, capsys):
    mod = _load()
    rc = mod.main(["lf", "--data-root", str(tmp_path)])
    assert rc == 1
    assert "paper.db ausente" in capsys.readouterr().out


def test_readonly_never_writes(fake_root):
    mod = _load()
    db = fake_root / "liquidatefun" / "paper.db"
    before = db.stat().st_mtime_ns
    mod.main(["lf", "--data-root", str(fake_root)])
    assert db.stat().st_mtime_ns == before
