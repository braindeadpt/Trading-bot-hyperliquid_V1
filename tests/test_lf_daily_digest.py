"""run_lf_daily_digest — digest composition contract with synthetic DBs."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "research" / "run_lf_daily_digest.py"

pytestmark = pytest.mark.unit


def _load():
    spec = importlib.util.spec_from_file_location("run_lf_daily_digest", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def fake_root(tmp_path):
    now = int(time.time() * 1000)
    lf = tmp_path / "liquidatefun"
    lf.mkdir(parents=True)
    con = sqlite3.connect(str(lf / "paper.db"))
    con.execute("CREATE TABLE lf_model_state (model TEXT, state TEXT, cause TEXT,"
                " since_ms INTEGER, nav_peak REAL, first_trade_ts_ms INTEGER)")
    con.execute("INSERT INTO lf_model_state VALUES ('M1','running','',0,1000,NULL)")
    con.execute("CREATE TABLE lf_nav (model TEXT, ts_ms INTEGER, nav REAL, realized REAL)")
    con.execute("INSERT INTO lf_nav VALUES ('M1',?,1000.0,0.0)", (now - 90_000_000,))
    con.execute("INSERT INTO lf_nav VALUES ('M1',?,1012.5,12.5)", (now - 1000,))
    con.execute("CREATE TABLE lf_positions (model TEXT, symbol TEXT, side TEXT,"
                " status TEXT, entry_ts_ms INTEGER, entry_price REAL)")
    con.execute("CREATE TABLE lf_decisions (model TEXT, ts_ms INTEGER)")
    con.execute("INSERT INTO lf_decisions VALUES ('M1',?)", (now - 3_600_000,))
    con.execute("CREATE TABLE lf_trades (model TEXT, symbol TEXT, entry_ts_ms INTEGER,"
                " exit_ts_ms INTEGER, dry INTEGER)")
    con.execute("INSERT INTO lf_trades VALUES ('M1','BTC',?,?,0)",
                (now - 80_000_000, now - 70_000_000))
    con.commit()
    con.close()
    (lf / "thetas.json").write_text(json.dumps({"theta1": {"BTC": 0.5}}))
    return tmp_path


def test_digest_includes_nav_delta_and_counts(fake_root):
    mod = _load()
    msg = mod.build_digest(fake_root)
    assert "M1" in msg
    assert "$1,012.50" in msg
    assert "+12.50" in msg  # 24h delta vs the older nav point
    assert "1 indep" in msg
    assert "Thetas ativos" in msg


def test_digest_reports_dry_when_no_experiment_start(fake_root):
    mod = _load()
    msg = mod.build_digest(fake_root)
    assert "DRY" in msg
    (fake_root / "liquidatefun" / "experiment_start.json").write_text(
        json.dumps({"ts_ms": int(time.time() * 1000) - 2 * 86_400_000}))
    msg2 = mod.build_digest(fake_root)
    assert "dia" in msg2 and "/ 90" in msg2


def test_digest_missing_paper_db_is_clean(tmp_path):
    mod = _load()
    (tmp_path / "liquidatefun").mkdir()
    msg = mod.build_digest(tmp_path)
    assert "paper.db ausente" in msg


def test_dry_run_prints_and_exits_zero(fake_root, capsys):
    mod = _load()
    rc = mod.main(["--dry-run", "--data-root", str(fake_root)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "digest diário" in out and "M1" in out


def test_digest_is_readonly(fake_root):
    mod = _load()
    db = fake_root / "liquidatefun" / "paper.db"
    before = db.stat().st_mtime_ns
    mod.build_digest(fake_root)
    assert db.stat().st_mtime_ns == before
