"""ServiceFreshnessMonitor — the anti-zombie watchdog (Boros incident
2026-12-03: daemon looped 15 days with a fresh loop heartbeat and zero
data writes, nothing paged).

Covers the owner's acceptance list:
  * stale DATA with fresh heartbeat-ish writes elsewhere -> alert
  * recovery -> one recovery message
  * no spam — one silence alert per episode + repeat only every 6h
  * high priority (error) when the service carries open positions
  * missing DB -> service skipped (not deployed here)
  * state persists across monitor instances (restart doesn't re-fire)

Run standalone:
    python tests/test_service_freshness.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import sqlite3

import pytest

from src.research.service_freshness import (
    PROBES, ServiceFreshnessMonitor, ServiceProbe)

pytestmark = pytest.mark.unit

HOUR_MS = 3_600_000
# anchored at the real clock so file-creation fallbacks (ctime) stay
# inside the thresholds they would see in production
import time as _time
NOW = int(_time.time() * 1000)


def _mk_boros_db(root: Path, last_log_ts: int, open_trades: int = 0,
                 hb_ts: int = 0) -> Path:
    """Minimal boros_shadow.db: data tables + the loop-heartbeat meta."""
    db = root / "data" / "research"
    db.mkdir(parents=True, exist_ok=True)
    path = db / "boros_shadow.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE boros_log (id INTEGER PRIMARY KEY,"
                " ts_ms INTEGER, kind TEXT, ref_id INTEGER, data TEXT)")
    con.execute("CREATE TABLE boros_trades (id INTEGER PRIMARY KEY,"
                " state TEXT)")
    con.execute("CREATE TABLE boros_meta (key TEXT PRIMARY KEY, value TEXT)")
    if last_log_ts:
        con.execute("INSERT INTO boros_log (ts_ms, kind) VALUES (?, 'snapshot')",
                    (last_log_ts,))
    for _ in range(open_trades):
        con.execute("INSERT INTO boros_trades (state) VALUES ('open')")
    if hb_ts:
        con.execute("INSERT INTO boros_meta (key, value) VALUES ('hb_ts_ms', ?)",
                    (str(hb_ts),))
    con.commit()
    con.close()
    return path


def _boros_probe() -> ServiceProbe:
    return next(p for p in PROBES if p.service == "boros-shadow")


def _monitor(tmp_path: Path, repeat_sec: float = 6 * 3600.0
             ) -> ServiceFreshnessMonitor:
    return ServiceFreshnessMonitor(
        tmp_path / "state.json", probes=( _boros_probe(), ),
        repeat_sec=repeat_sec, root=tmp_path)


# ─── the zombie case: heartbeat fresh, data stale ─────────────────────

def test_stale_data_with_fresh_heartbeat_alerts(tmp_path):
    """The exact Boros failure: hb_ts_ms updates every minute (the loop
    is alive) while boros_log — the DATA — is 15 days stale. The probe
    reads only the data table, so the alert must fire."""
    stale_data = NOW - 15 * 24 * HOUR_MS
    _mk_boros_db(tmp_path, last_log_ts=stale_data, hb_ts=NOW - 60_000)
    mon = _monitor(tmp_path)
    alerts = mon.evaluate(NOW, force=True)
    assert len(alerts) == 1
    a = alerts[0]
    assert a.kind == "silence"
    assert "boros-shadow" in a.message
    assert "15.0d" in a.message


def test_fresh_data_no_alert(tmp_path):
    _mk_boros_db(tmp_path, last_log_ts=NOW - 30 * 60_000)
    mon = _monitor(tmp_path)
    assert mon.evaluate(NOW, force=True) == []


def test_silence_fires_once_then_repeat_only_after_6h(tmp_path):
    stale = NOW - 10 * HOUR_MS
    _mk_boros_db(tmp_path, last_log_ts=stale)
    mon = _monitor(tmp_path)
    first = mon.evaluate(NOW, force=True)
    assert [a.kind for a in first] == ["silence"]
    # same round, an hour later, two hours later — silence, no repeat
    assert mon.evaluate(NOW + HOUR_MS, force=True) == []
    assert mon.evaluate(NOW + 2 * HOUR_MS, force=True) == []
    # at 6h the episode re-pages, marked as repeat
    rep = mon.evaluate(NOW + 6 * HOUR_MS, force=True)
    assert [a.kind for a in rep] == ["repeat"]
    assert "episódio aberto" in rep[0].message
    # and not again before the next 6h
    assert mon.evaluate(NOW + 7 * HOUR_MS, force=True) == []


def test_recovery_message_once_then_quiet(tmp_path):
    stale = NOW - 10 * HOUR_MS
    db = _mk_boros_db(tmp_path, last_log_ts=stale)
    mon = _monitor(tmp_path)
    assert len(mon.evaluate(NOW, force=True)) == 1
    # daemon comes back: fresh data row lands
    con = sqlite3.connect(db)
    con.execute("INSERT INTO boros_log (ts_ms, kind) VALUES (?, 'snapshot')",
                (NOW + 5 * HOUR_MS,))
    con.commit()
    con.close()
    rec = mon.evaluate(NOW + 5 * HOUR_MS, force=True)
    assert [a.kind for a in rec] == ["recovery"]
    assert "RECOVERED" in rec[0].message
    # stays quiet while fresh (the row written at +5h is 1h old at +6h)
    assert mon.evaluate(NOW + 6 * HOUR_MS, force=True) == []
    # but if no NEW data lands after the recovery, the service going
    # stale again is a NEW episode and must page again — recovery is
    # not a mute button
    rep = mon.evaluate(NOW + 9 * HOUR_MS, force=True)
    assert [a.kind for a in rep] == ["silence"]


def test_open_position_raises_priority(tmp_path):
    stale = NOW - 10 * HOUR_MS
    _mk_boros_db(tmp_path, last_log_ts=stale, open_trades=1)
    mon = _monitor(tmp_path)
    a = mon.evaluate(NOW, force=True)[0]
    assert a.level == "error"
    assert "PRIORIDADE ALTA" in a.message
    assert "1 posição" in a.message


def test_no_open_position_is_warning(tmp_path):
    stale = NOW - 10 * HOUR_MS
    _mk_boros_db(tmp_path, last_log_ts=stale, open_trades=0)
    mon = _monitor(tmp_path)
    a = mon.evaluate(NOW, force=True)[0]
    assert a.level == "warning"
    assert "PRIORIDADE ALTA" not in a.message


def test_recovery_uses_silence_level(tmp_path):
    stale = NOW - 10 * HOUR_MS
    db = _mk_boros_db(tmp_path, last_log_ts=stale, open_trades=1)
    mon = _monitor(tmp_path)
    mon.evaluate(NOW, force=True)
    con = sqlite3.connect(db)
    con.execute("INSERT INTO boros_log (ts_ms, kind) VALUES (?, 'snapshot')",
                (NOW + HOUR_MS,))
    con.commit()
    con.close()
    rec = mon.evaluate(NOW + HOUR_MS, force=True)[0]
    assert rec.kind == "recovery"
    assert rec.level == "error"  # the silence paged at error — so does recovery


# ─── deployment scoping + persistence ─────────────────────────────────

def test_missing_db_is_skipped(tmp_path):
    """No ledger file here = the daemon isn't deployed on this host —
    not an outage."""
    mon = _monitor(tmp_path)
    assert mon.evaluate(NOW, force=True) == []


def test_state_persists_across_restart_no_refire(tmp_path):
    stale = NOW - 10 * HOUR_MS
    _mk_boros_db(tmp_path, last_log_ts=stale)
    mon1 = _monitor(tmp_path)
    assert len(mon1.evaluate(NOW, force=True)) == 1
    # simulate a bot restart: brand-new monitor instance, same state file
    mon2 = _monitor(tmp_path)
    assert mon2.evaluate(NOW + 30 * 60_000, force=True) == []
    # but the 6h repeat still fires on the original cadence
    rep = mon2.evaluate(NOW + 6 * HOUR_MS, force=True)
    assert [a.kind for a in rep] == ["repeat"]


def test_zero_rows_uses_file_birth_anchor(tmp_path):
    """A ledger that exists but never received one data row: the file's
    creation time anchors the silence so a never-written daemon still
    alerts — but a newborn ledger gets its grace inside the threshold."""
    _mk_boros_db(tmp_path, last_log_ts=0)  # tables exist, zero rows
    mon = _monitor(tmp_path)
    # file was just created -> within the 3h threshold -> no alert
    assert mon.evaluate(NOW, force=True) == []


def test_eval_throttled_unless_forced(tmp_path):
    stale = NOW - 10 * HOUR_MS
    _mk_boros_db(tmp_path, last_log_ts=stale)
    mon = _monitor(tmp_path)
    assert len(mon.evaluate(NOW, force=True)) == 1
    # unforced immediate re-eval returns nothing (throttle), even though
    # a repeat might be due — cheap funding-loop calls stay cheap
    assert mon.evaluate(NOW + 6 * HOUR_MS, force=False) == []


def test_engine_monitor_failure_warns_throttled(tmp_path, caplog):
    """Owner decision 2026-12-19: a failure of the watchdog itself must
    never be silent — engine logs it at WARNING, throttled to 1x/hour
    so a persistently broken probe can't spam either."""
    import logging
    import types
    from src.core.engine import TradingEngine

    class _Broken:
        def evaluate(self):
            raise RuntimeError("probe exploded")

    fake = types.SimpleNamespace(
        _config={}, _service_freshness_monitor=_Broken())
    with caplog.at_level(logging.WARNING):
        TradingEngine.evaluate_service_freshness(fake)
        TradingEngine.evaluate_service_freshness(fake)   # inside 1h
    warns = [r for r in caplog.records
             if r.levelno == logging.WARNING
             and "service freshness evaluation failed" in r.message]
    assert len(warns) == 1                    # throttled, not silent
    # after the throttle window the warning re-arms
    fake._sf_warn_ts -= 3601.0
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        TradingEngine.evaluate_service_freshness(fake)
    warns = [r for r in caplog.records
             if r.levelno == logging.WARNING
             and "service freshness evaluation failed" in r.message]
    assert len(warns) == 1


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
