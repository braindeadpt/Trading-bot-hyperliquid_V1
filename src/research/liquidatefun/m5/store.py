"""M5 isolated storage — data/liquidatefun/m5/ only, fail-closed.

Owner directive (2026-12-19): the M5 subsystem writes ONLY inside
``data/liquidatefun/m5/`` and in its own tables ``lf_m5_*`` /
``lf_agent_changes`` (plus the shared paper ledger rows with model='M5'
written by paper.py itself — the ledger is shared infrastructure, not
agent-writable surface).

``assert_m5_path`` is the hard gate every file write in this package goes
through: anything outside the M5 directory is refused BEFORE the write —
fail-closed, with a test. Ledger access happens exclusively through
paper.py's own API.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

M5_DIR = Path("data/liquidatefun/m5")
DEFAULT_M5_DB = M5_DIR / "m5.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lf_m5_specs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL UNIQUE,
    spec_json TEXT NOT NULL,
    name TEXT,
    status TEXT NOT NULL,
    proposed_ts_ms INTEGER NOT NULL,
    effective_ts_ms INTEGER,
    session_uuid TEXT,
    justification TEXT,
    sources_json TEXT,
    backtest_json TEXT,
    pitfalls_json TEXT,
    cause TEXT
);
CREATE INDEX IF NOT EXISTS idx_lf_m5_specs_status ON lf_m5_specs(status, proposed_ts_ms);
CREATE TABLE IF NOT EXISTS lf_agent_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    old_sha256 TEXT,
    new_sha256 TEXT NOT NULL,
    diff_json TEXT NOT NULL,
    justification TEXT,
    sources_json TEXT,
    backtest_json TEXT,
    pitfalls_json TEXT,
    pnl_usd_at_change REAL,
    nav_at_change REAL,
    spec_name TEXT,
    session_uuid TEXT
);
CREATE INDEX IF NOT EXISTS idx_lf_agent_changes_ts ON lf_agent_changes(ts_ms);
CREATE TABLE IF NOT EXISTS lf_m5_backtests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    backtest_id TEXT NOT NULL UNIQUE,
    ts_ms INTEGER NOT NULL,
    session_uuid TEXT,
    spec_sha256 TEXT NOT NULL,
    window_start_ms INTEGER NOT NULL,
    window_end_ms INTEGER NOT NULL,
    metrics_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lf_m5_backtests ON lf_m5_backtests(spec_sha256);
CREATE TABLE IF NOT EXISTS lf_m5_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_uuid TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    start_ts_ms INTEGER NOT NULL,
    end_ts_ms INTEGER,
    status TEXT NOT NULL,
    outcome TEXT,
    steps INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cause TEXT
);
CREATE INDEX IF NOT EXISTS idx_lf_m5_sessions_ts ON lf_m5_sessions(start_ts_ms);
CREATE TABLE IF NOT EXISTS lf_m5_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_uuid TEXT NOT NULL,
    step_n INTEGER NOT NULL,
    ts_ms INTEGER NOT NULL,
    kind TEXT NOT NULL,
    tool_name TEXT,
    tool_args_json TEXT,
    tool_result_excerpt TEXT,
    tokens_in INTEGER,
    tokens_out INTEGER,
    cost_usd REAL,
    latency_ms INTEGER,
    detail_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_lf_m5_steps ON lf_m5_steps(session_uuid, step_n);
CREATE TABLE IF NOT EXISTS lf_m5_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def assert_m5_path(path: Path, base_dir: Path = M5_DIR) -> Path:
    """Hard write-isolation gate: resolve and require containment inside the
    M5 directory. Raises IsolationError BEFORE any write happens."""
    resolved = Path(path).resolve()
    base = Path(base_dir).resolve()
    try:
        resolved.relative_to(base)
    except ValueError:
        raise IsolationError(
            f"write outside the M5 directory refused: {resolved} not under {base}")
    return resolved


def m5_base_dir(path: Path) -> Path:
    """The enclosing ``.../liquidatefun/m5`` directory of a path — or raise.
    Containment is structural, not self-referential: a db path is valid only
    when it lives INSIDE a directory literally named ``m5`` whose parent is
    literally named ``liquidatefun``. Anything else (a paper.db path, a
    recorder path, an escape via '..', a bare tmp file) refuses before any
    write — the gate cannot be satisfied by the file's own parent."""
    resolved = Path(path).resolve()
    parts = resolved.parts
    for i in range(len(parts) - 1, 0, -1):
        if parts[i] == "m5" and i >= 1 and parts[i - 1] == "liquidatefun":
            return Path(*parts[: i + 1])
    raise IsolationError(
        f"path is not inside a 'liquidatefun/m5' directory: {resolved}")


class IsolationError(Exception):
    """A write outside data/liquidatefun/m5/ was attempted and refused."""


class M5Store:
    """Append-only writer for the M5 tables. All time injectable."""

    def __init__(self, db_path: Path = DEFAULT_M5_DB,
                 now_ms: Callable[[], int] = lambda: int(time.time() * 1000)) -> None:
        self.db_path = Path(db_path)
        self._now_ms = now_ms
        self._con: Optional[sqlite3.Connection] = None

    def connect(self) -> sqlite3.Connection:
        if self._con is None:
            # structural isolation gate — refuses BEFORE any write when the
            # db is not inside a real liquidatefun/m5 directory tree
            base = m5_base_dir(self.db_path)
            assert_m5_path(self.db_path, base)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._con = sqlite3.connect(str(self.db_path), timeout=10.0)
            self._con.row_factory = sqlite3.Row
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA synchronous=NORMAL")
            self._con.executescript(_SCHEMA)
            self._con.commit()
        return self._con

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    # -- specs ------------------------------------------------------------

    def insert_spec(self, sha256: str, spec_json: str, name: Optional[str],
                    status: str, proposed_ts_ms: int, session_uuid: Optional[str],
                    justification: Optional[str], sources_json: Optional[str],
                    backtest_json: Optional[str], pitfalls_json: Optional[str],
                    cause: Optional[str] = None) -> None:
        self.connect().execute(
            "INSERT OR IGNORE INTO lf_m5_specs (sha256, spec_json, name, status,"
            " proposed_ts_ms, session_uuid, justification, sources_json,"
            " backtest_json, pitfalls_json, cause) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (sha256, spec_json, name, status, int(proposed_ts_ms), session_uuid,
             justification, sources_json, backtest_json, pitfalls_json, cause))
        self.connect().commit()

    def restage_spec(self, sha256: str, spec_json: str, name: Optional[str],
                     proposed_ts_ms: int, session_uuid: Optional[str],
                     justification: Optional[str], sources_json: Optional[str],
                     backtest_json: Optional[str], pitfalls_json: Optional[str]) -> None:
        self.connect().execute(
            "UPDATE lf_m5_specs SET spec_json=?, name=?, status='pending',"
            " proposed_ts_ms=?, effective_ts_ms=NULL, session_uuid=?,"
            " justification=?, sources_json=?, backtest_json=?, pitfalls_json=?,"
            " cause=NULL WHERE sha256=?",
            (spec_json, name, int(proposed_ts_ms), session_uuid, justification,
             sources_json, backtest_json, pitfalls_json, sha256))
        self.connect().commit()

    def set_spec_status(self, sha256: str, status: str,
                        effective_ts_ms: Optional[int] = None,
                        cause: Optional[str] = None) -> None:
        self.connect().execute(
            "UPDATE lf_m5_specs SET status=?, effective_ts_ms=COALESCE(?, effective_ts_ms),"
            " cause=COALESCE(?, cause) WHERE sha256=?",
            (status, effective_ts_ms, cause, sha256))
        self.connect().commit()

    def specs_by_status(self, status: str) -> List[Dict[str, Any]]:
        rows = self.connect().execute(
            "SELECT * FROM lf_m5_specs WHERE status=? ORDER BY proposed_ts_ms",
            (status,)).fetchall()
        return [dict(r) for r in rows]

    def active_spec_row(self) -> Optional[Dict[str, Any]]:
        row = self.connect().execute(
            "SELECT * FROM lf_m5_specs WHERE status='active'"
            " ORDER BY effective_ts_ms DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def spec_row(self, sha256: str) -> Optional[Dict[str, Any]]:
        row = self.connect().execute(
            "SELECT * FROM lf_m5_specs WHERE sha256=?", (sha256,)).fetchone()
        return dict(row) if row else None

    # -- changes -----------------------------------------------------------

    def insert_change(self, ts_ms: int, old_sha256: Optional[str], new_sha256: str,
                      diff_json: str, justification: Optional[str],
                      sources_json: Optional[str], backtest_json: Optional[str],
                      pitfalls_json: Optional[str], pnl_usd: Optional[float],
                      nav: Optional[float], spec_name: Optional[str],
                      session_uuid: Optional[str]) -> None:
        self.connect().execute(
            "INSERT INTO lf_agent_changes (ts_ms, old_sha256, new_sha256, diff_json,"
            " justification, sources_json, backtest_json, pitfalls_json,"
            " pnl_usd_at_change, nav_at_change, spec_name, session_uuid)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(ts_ms), old_sha256, new_sha256, diff_json, justification,
             sources_json, backtest_json, pitfalls_json, pnl_usd, nav,
             spec_name, session_uuid))
        self.connect().commit()

    def changes(self) -> List[Dict[str, Any]]:
        rows = self.connect().execute(
            "SELECT * FROM lf_agent_changes ORDER BY ts_ms").fetchall()
        return [dict(r) for r in rows]

    # -- backtests ----------------------------------------------------------

    def insert_backtest(self, backtest_id: str, ts_ms: int,
                        session_uuid: Optional[str], spec_sha256: str,
                        window_start_ms: int, window_end_ms: int,
                        metrics_json: str) -> None:
        self.connect().execute(
            "INSERT OR IGNORE INTO lf_m5_backtests (backtest_id, ts_ms, session_uuid,"
            " spec_sha256, window_start_ms, window_end_ms, metrics_json)"
            " VALUES (?,?,?,?,?,?,?)",
            (backtest_id, int(ts_ms), session_uuid, spec_sha256,
             int(window_start_ms), int(window_end_ms), metrics_json))
        self.connect().commit()

    def backtest_row(self, backtest_id: str) -> Optional[Dict[str, Any]]:
        row = self.connect().execute(
            "SELECT * FROM lf_m5_backtests WHERE backtest_id=?",
            (backtest_id,)).fetchone()
        return dict(row) if row else None

    # -- sessions/steps ------------------------------------------------------

    def insert_session(self, session_uuid: str, kind: str, start_ts_ms: int) -> None:
        self.connect().execute(
            "INSERT OR IGNORE INTO lf_m5_sessions (session_uuid, kind, start_ts_ms, status)"
            " VALUES (?,?,?,?)",
            (session_uuid, kind, int(start_ts_ms), "running"))
        self.connect().commit()

    def finish_session(self, session_uuid: str, end_ts_ms: int, outcome: str,
                       steps: int, cost_usd: float, tokens_in: int,
                       tokens_out: int, cause: Optional[str] = None) -> None:
        self.connect().execute(
            "UPDATE lf_m5_sessions SET end_ts_ms=?, status='finished', outcome=?,"
            " steps=?, cost_usd=?, tokens_in=?, tokens_out=?, cause=?"
            " WHERE session_uuid=?",
            (int(end_ts_ms), outcome, int(steps), float(cost_usd), int(tokens_in),
             int(tokens_out), cause, session_uuid))
        self.connect().commit()

    def insert_step(self, session_uuid: str, step_n: int, ts_ms: int, kind: str,
                    tool_name: Optional[str] = None,
                    tool_args_json: Optional[str] = None,
                    tool_result_excerpt: Optional[str] = None,
                    tokens_in: Optional[int] = None,
                    tokens_out: Optional[int] = None,
                    cost_usd: Optional[float] = None,
                    latency_ms: Optional[int] = None,
                    detail_json: Optional[str] = None) -> None:
        self.connect().execute(
            "INSERT INTO lf_m5_steps (session_uuid, step_n, ts_ms, kind, tool_name,"
            " tool_args_json, tool_result_excerpt, tokens_in, tokens_out,"
            " cost_usd, latency_ms, detail_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (session_uuid, int(step_n), int(ts_ms), kind, tool_name, tool_args_json,
             tool_result_excerpt, tokens_in, tokens_out, cost_usd, latency_ms,
             detail_json))
        self.connect().commit()

    def session_steps(self, session_uuid: str) -> List[Dict[str, Any]]:
        rows = self.connect().execute(
            "SELECT * FROM lf_m5_steps WHERE session_uuid=? ORDER BY step_n",
            (session_uuid,)).fetchall()
        return [dict(r) for r in rows]

    # -- meta/cost -------------------------------------------------------------

    def meta_get(self, key: str) -> Optional[str]:
        row = self.connect().execute(
            "SELECT value FROM lf_m5_meta WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def meta_set(self, key: str, value: str) -> None:
        self.connect().execute(
            "INSERT OR REPLACE INTO lf_m5_meta (key, value) VALUES (?,?)",
            (key, value))
        self.connect().commit()

    def daily_cost_usd(self, day: str) -> float:
        """M5-only Marin spend of one UTC day — the daily cost ceiling input."""
        row = self.connect().execute(
            "SELECT COALESCE(SUM(s.cost_usd),0) AS c FROM lf_m5_steps s"
            " WHERE s.cost_usd IS NOT NULL"
            " AND date(s.ts_ms/1000, 'unixepoch') = ?", (day,)).fetchone()
        return float(row["c"] or 0.0)
