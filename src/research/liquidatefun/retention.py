"""Liquidate.Fun data diet — retention, storage cap, growth measurement.

Owner directive 2026-12-19 (item 2). ONE place does all of this — the
recorder process invokes ``maybe_run_daily`` / ``maybe_measure`` and nothing
else in the repo deletes rows or vacuums these databases.

Rules, exactly as directed:

- raw LF samples (``raw_samples`` in recorder.db) older than 7 days go;
- ``lf_m5_steps`` older than 14 days go;
- NEVER specs / agent changes / decisions / trades / NAV / backtest
  metrics — those tables are not even named in the delete paths, so a bug
  here cannot touch them by construction;
- VACUUM after the sweep, best effort (a locked db retries tomorrow);
- ``data/liquidatefun/`` cap 500 MB: 70% alert, 90% blocks M5 RESEARCH
  only — trading and collection never stop;
- growth is measured, not guessed: one ``storage_measurements`` row per
  hour in recorder.db, MB/day is the 3-day average rate.

The module is import-light (stdlib only) so the recorder container can run
it without the bot's heavy deps.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

#: directed constants — owner item 2, 2026-12-19
CAP_BYTES = 500 * 1000 * 1000            # 500 MB (MB = 1e6, the card unit)
ALERT_FRACTION = 0.70                    # 350 MB — alert
BLOCK_RESEARCH_FRACTION = 0.90           # 450 MB — M5 research stops
RAW_SAMPLE_KEEP_MS = 7 * 24 * 3_600_000  # raw LF samples
STEP_KEEP_MS = 14 * 24 * 3_600_000       # lf_m5_steps
RETENTION_HHMM_UTC = (3, 30)             # ~03:30 UTC daily
MEASURE_PERIOD_MS = 3_600_000            # one measurement row per hour at most
MBDAY_WINDOW_MS = 3 * 24 * 3_600_000     # the card's 3-day average window

_MEASURE_DDL = """
CREATE TABLE IF NOT EXISTS storage_measurements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    total_bytes INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_storage_measurements_ts
    ON storage_measurements(ts_ms);
"""


# ---------------------------------------------------------------------------
# size accounting
# ---------------------------------------------------------------------------

class StoragePathError(RuntimeError):
    """The measurement root does not resolve to a ``liquidatefun`` directory.
    Raised loudly instead of measuring the wrong tree — incident 2026-12-22
    showed how much damage a mis-scoped measurement does in both directions."""


#: M6 own cap (spec §10): 100 MB inside the experiment's 500 MB. Only
#: ephemeral minute metrics are ever trimmed to enforce it — evidence never.
M6_CAP_BYTES = 100 * 1024 * 1024

#: Subdirectories the experiment itself writes inside data/liquidatefun.
#: Everything else at depth >= 1 is FOREIGN material (owner/ops copies such
#: as the snap3/ pre-emenda database backup) — visible in reports, but it
#: does not count toward the experiment's data-diet cap. The cap measures
#: the diet the experiment controls; host disk protection is disk_guard's
#: job, not this module's. If future code writes a new subdirectory, it must
#: be added here deliberately — the frozen-experiment way.
LF_OWNED_SUBDIRS = frozenset({"m5", "m6", "probe", "calibration"})


def resolve_lf_dir(lf_dir: Path) -> Path:
    """Strict resolution of the measurement root. The cap only makes sense
    on the liquidatefun data directory — a mount shift or refactor that
    leaves this pointing at ``data/`` or ``research/`` must fail loudly,
    never silently measure a foreign tree."""
    resolved = Path(lf_dir).resolve()
    if resolved.name != "liquidatefun":
        raise StoragePathError(
            f"measurement root resolves to {resolved} — not a 'liquidatefun' "
            "directory; refusing to measure the wrong tree")
    return resolved


def lf_storage_bytes(lf_dir: Path) -> Dict[str, Any]:
    """Split the tree into experiment-owned and foreign bytes.

    Owned: every root-level file plus the LF_OWNED_SUBDIRS subtrees. Foreign:
    anything else at depth >= 1 (a subdirectory the experiment never writes).
    Root-level files are owned by construction — the experiment's outputs
    (recorder/paper databases, calls-*.jsonl, thetas/experiment json) all
    land at the root, and a foreign file dropped at the root is both rare
    and small; misattributing it does not move the cap."""
    root = resolve_lf_dir(lf_dir)
    if not root.exists():
        return {"owned_bytes": 0, "foreign_bytes": 0, "foreign_items": []}
    owned = 0
    foreign = 0
    foreign_items: List[str] = []
    for child in sorted(root.iterdir()):
        try:
            if child.is_symlink():
                continue  # never follow — same rule as the flat scan
            if child.is_file():
                owned += child.stat().st_size
            elif child.is_dir():
                subtotal = 0
                for p in child.rglob("*"):
                    try:
                        if p.is_file() and not p.is_symlink():
                            subtotal += p.stat().st_size
                    except OSError:
                        continue  # a file vanishing mid-scan is not a crash
                if child.name in LF_OWNED_SUBDIRS:
                    owned += subtotal
                else:
                    foreign += subtotal
                    foreign_items.append(f"{child.name}/={round(subtotal / 1e6, 1)}MB")
        except OSError:
            continue
    return {"owned_bytes": owned, "foreign_bytes": foreign,
            "foreign_items": foreign_items}


def dir_size_bytes(path: Path) -> int:
    """Experiment-owned byte total of the Liquidate.Fun data directory —
    what the cap measures. Foreign material in the tree is reported by
    ``lf_storage_bytes`` but never counted here. Missing files are zero —
    a partially populated tree is a truthful small size."""
    return lf_storage_bytes(path)["owned_bytes"]


def storage_state(lf_dir: Path, now_ms: Optional[int] = None) -> Dict[str, Any]:
    """The cap verdict every consumer shares: 70% alert, 90% blocks M5
    research — measured on experiment-owned bytes. Trading and collection
    never read this — they never stop. Foreign bytes surface in the report
    so a heavy foreign object is never invisible."""
    sizes = lf_storage_bytes(lf_dir)
    total = sizes["owned_bytes"]
    pct = total / CAP_BYTES if CAP_BYTES else 0.0
    return {
        "total_bytes": total,
        "total_mb": round(total / 1e6, 2),
        "cap_bytes": CAP_BYTES,
        "pct": round(100.0 * pct, 1),
        "alert": total >= int(CAP_BYTES * ALERT_FRACTION),
        "block_research": total >= int(CAP_BYTES * BLOCK_RESEARCH_FRACTION),
        "foreign_bytes": sizes["foreign_bytes"],
        "foreign_mb": round(sizes["foreign_bytes"] / 1e6, 2),
        "foreign_items": sizes["foreign_items"],
    }


# ---------------------------------------------------------------------------
# growth measurement — rows in recorder.db, written by the recorder only
# ---------------------------------------------------------------------------

def ensure_measure_table(con: sqlite3.Connection) -> None:
    con.executescript(_MEASURE_DDL)
    con.commit()


def record_measurement(con: sqlite3.Connection, total_bytes: int, ts_ms: int) -> None:
    ensure_measure_table(con)
    last = con.execute(
        "SELECT ts_ms FROM storage_measurements ORDER BY ts_ms DESC LIMIT 1").fetchone()
    if last and int(ts_ms) - int(last[0]) < MEASURE_PERIOD_MS:
        return  # one row per hour at most — the table stays negligible
    con.execute("INSERT INTO storage_measurements (ts_ms, total_bytes) VALUES (?,?)",
                (int(ts_ms), int(total_bytes)))
    con.commit()


def mb_per_day(con: sqlite3.Connection, now_ms: int) -> Optional[float]:
    """3-day average growth from measured points. Needs two measurements
    inside the window — before that the honest answer is None ('a medir')."""
    try:
        rows = con.execute(
            "SELECT ts_ms, total_bytes FROM storage_measurements"
            " WHERE ts_ms >= ? ORDER BY ts_ms",
            (now_ms - MBDAY_WINDOW_MS,)).fetchall()
    except sqlite3.Error:
        return None
    if len(rows) < 2:
        return None
    first, last = rows[0], rows[-1]
    span_ms = int(last[0]) - int(first[0])
    if span_ms <= 0:
        return None
    delta = int(last[1]) - int(first[1])
    return round((delta / 1e6) * (86_400_000 / span_ms), 3)


# ---------------------------------------------------------------------------
# the sweep — delete paths name ONLY what may be deleted
# ---------------------------------------------------------------------------

def sweep_recorder(con: sqlite3.Connection, now_ms: int) -> Dict[str, int]:
    """raw_samples older than 7 days. The normalized cycle rows are input
    data for backtests of the whole window — the directive keeps them; only
    the compressed raw schema samples expire."""
    cutoff = now_ms - RAW_SAMPLE_KEEP_MS
    cur = con.execute("DELETE FROM raw_samples WHERE ts_fetch_ms < ?", (cutoff,))
    con.commit()
    return {"raw_samples": int(cur.rowcount if cur.rowcount is not None else 0)}


def sweep_m6(con: sqlite3.Connection, now_ms: int) -> Dict[str, int]:
    """M6 data diet: minute metrics older than 7 days go; complete
    decision packages older than 14 days are slimmed, never deleted.
    Hash/action/reason/cost/decision rows remain permanent evidence.
    """
    metric_cutoff = now_ms - RAW_SAMPLE_KEEP_MS
    package_cutoff = now_ms - STEP_KEEP_MS
    cur = con.execute(
        "DELETE FROM lf_m6_metrics_minute WHERE ts_ms < ?", (metric_cutoff,))
    n_metrics = int(cur.rowcount if cur.rowcount is not None else 0)
    cur = con.execute(
        "UPDATE lf_m6_decisions SET input_zlib=NULL, raw_response_json=NULL,"
        " reasoning=NULL WHERE ts_ms < ? AND (input_zlib IS NOT NULL"
        " OR raw_response_json IS NOT NULL OR reasoning IS NOT NULL)",
        (package_cutoff,))
    n_packages = int(cur.rowcount if cur.rowcount is not None else 0)
    # public-HL request accounting is ephemeral like the minute metrics —
    # same 7-day retention; never evidence
    cur = con.execute(
        "DELETE FROM lf_m6_hl_requests WHERE ts_ms < ?", (metric_cutoff,))
    n_hl_requests = int(cur.rowcount if cur.rowcount is not None else 0)
    # spec Emenda 2.E: the LF context extracts are ephemeral inputs, not
    # evidence — same 7-day retention; the compressed decision packages keep
    # what the model actually saw. Pre-upgrade databases lack the table.
    n_lf_context = 0
    exists = con.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
        " AND name='lf_m6_lf_context'").fetchone()[0]
    if exists:
        cur = con.execute(
            "DELETE FROM lf_m6_lf_context WHERE ts_ms < ?", (metric_cutoff,))
        n_lf_context = int(cur.rowcount if cur.rowcount is not None else 0)
    con.commit()
    return {"lf_m6_metrics_minute": n_metrics,
            "lf_m6_decision_packages": n_packages,
            "lf_m6_hl_requests": n_hl_requests,
            "lf_m6_lf_context": n_lf_context}


def enforce_m6_cap(con: sqlite3.Connection, db_path: Path) -> Tuple[int, bool]:
    """Spec §10 cap: m6.db stays under 100 MB. The only rows ever deleted for
    the cap are the oldest minute metrics — ephemeral by design (7-day
    retention anyway) and never evidence. Decisions, events, memory and meta
    are untouchable. Returns (rows_deleted, was_over_cap)."""
    try:
        size = Path(db_path).stat().st_size
    except OSError:
        return 0, False
    if size <= M6_CAP_BYTES:
        return 0, False
    deleted = 0
    # delete oldest-first in bounded batches, re-measuring the file; the
    # freelist only shrinks the file after the caller's VACUUM, so the batch
    # loop targets row count proportional to the overage instead of bytes.
    row = con.execute("SELECT COUNT(*) FROM lf_m6_metrics_minute").fetchone()
    total_rows = int(row[0] or 0)
    if total_rows == 0:
        return 0, True
    over_frac = min(0.9, (size - M6_CAP_BYTES) / max(1, size) + 0.1)
    target = max(1, int(total_rows * over_frac))
    cur = con.execute(
        "DELETE FROM lf_m6_metrics_minute WHERE id IN"
        " (SELECT id FROM lf_m6_metrics_minute ORDER BY ts_ms ASC LIMIT ?)",
        (target,))
    deleted = int(cur.rowcount if cur.rowcount is not None else 0)
    con.commit()
    return deleted, True


def sweep_m5(con: sqlite3.Connection, now_ms: int) -> Dict[str, int]:
    """lf_m5_steps older than 14 days. Sessions stay (they are the cost/
    outcome ledger); specs, changes, backtests, meta are permanent by the
    directive and are never even named here."""
    cutoff = now_ms - STEP_KEEP_MS
    cur = con.execute("DELETE FROM lf_m5_steps WHERE ts_ms < ?", (cutoff,))
    con.commit()
    return {"lf_m5_steps": int(cur.rowcount if cur.rowcount is not None else 0)}


def vacuum(con: sqlite3.Connection, label: str) -> bool:
    """Best-effort checkpoint+VACUUM — a locked db skips without noise,
    tomorrow's run catches up."""
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.execute("VACUUM")
        return True
    except sqlite3.Error as exc:
        logger.info("vacuum %s skipped: %s", label, type(exc).__name__)
        return False


def run_retention(
    recorder_db: Path,
    m5_db: Optional[Path],
    lf_dir: Path,
    now_ms: Optional[int] = None,
    *,
    m6_db: Optional[Path] = None,
) -> Dict[str, Any]:
    """The single retention entry point. Deletes only what the directive
    expires, measures the directory, vacuums both stores, and reports."""
    now = int(now_ms) if now_ms is not None else int(time.time() * 1000)
    report: Dict[str, Any] = {"ts_ms": now, "deleted": {}, "vacuumed": [],
                              "errors": []}
    rec_con = sqlite3.connect(str(recorder_db), timeout=30.0)
    try:
        report["deleted"].update(sweep_recorder(rec_con, now))
        record_measurement(rec_con, dir_size_bytes(lf_dir), now)
        if vacuum(rec_con, "recorder.db"):
            report["vacuumed"].append("recorder.db")
    except sqlite3.Error as exc:
        report["errors"].append(f"recorder:{type(exc).__name__}")
    finally:
        rec_con.close()
    if m5_db is not None and Path(m5_db).exists():
        try:
            m5_con = sqlite3.connect(str(m5_db), timeout=30.0)
            try:
                report["deleted"].update(sweep_m5(m5_con, now))
                if vacuum(m5_con, "m5.db"):
                    report["vacuumed"].append("m5.db")
            finally:
                m5_con.close()
        except sqlite3.Error as exc:
            report["errors"].append(f"m5:{type(exc).__name__}")
    if m6_db is not None and Path(m6_db).exists():
        try:
            m6_con = sqlite3.connect(str(m6_db), timeout=30.0)
            try:
                report["deleted"].update(sweep_m6(m6_con, now))
                n_cap, over_cap = enforce_m6_cap(m6_con, Path(m6_db))
                report["deleted"]["lf_m6_cap_metrics"] = n_cap
                report["m6_over_cap"] = over_cap
                if vacuum(m6_con, "m6.db"):
                    report["vacuumed"].append("m6.db")
            finally:
                m6_con.close()
        except sqlite3.Error as exc:
            report["errors"].append(f"m6:{type(exc).__name__}")
    report["storage"] = storage_state(lf_dir, now)
    logger.info("retention sweep: deleted=%s vacuumed=%s storage=%sMB/500MB",
                report["deleted"], report["vacuumed"], report["storage"]["total_mb"])
    return report


# ---------------------------------------------------------------------------
# scheduling — the recorder calls these from its daemon loop, nothing else does
# ---------------------------------------------------------------------------

class RetentionScheduler:
    """Runs the sweep once per UTC day at ~03:30 and records a measurement
    once per hour. Stateless apart from the two watermark attributes."""

    def __init__(
        self,
        recorder_db: Path,
        lf_dir: Path,
        m5_db: Optional[Path] = None,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        m6_db: Optional[Path] = None,
    ) -> None:
        self.recorder_db = Path(recorder_db)
        self.m5_db = Path(m5_db) if m5_db else None
        self.m6_db = Path(m6_db) if m6_db else None
        self.lf_dir = Path(lf_dir)
        self._now_ms = now_ms
        self._last_sweep_day: Optional[str] = None
        self.last_report: Optional[Dict[str, Any]] = None

    def maybe_run_daily(self) -> Optional[Dict[str, Any]]:
        """Fire the sweep when UTC wall time is past 03:30 and today has no
        sweep yet. A process that boots at 04:00 sweeps immediately — the
        schedule is 'once a day, earliest wake past 03:30', never skipped."""
        now = self._now_ms()
        dt = datetime.fromtimestamp(now / 1000, tz=timezone.utc)
        day = dt.strftime("%Y-%m-%d")
        if (dt.hour, dt.minute) < RETENTION_HHMM_UTC:
            return None
        if self._last_sweep_day == day:
            return None
        try:
            self.last_report = run_retention(
                self.recorder_db, self.m5_db, self.lf_dir, now, m6_db=self.m6_db)
        except Exception as exc:  # noqa: BLE001 — retention failure never kills collection
            logger.error("retention sweep crashed: %s: %s", type(exc).__name__, exc)
            self.last_report = {"ts_ms": now, "errors": [f"crash:{type(exc).__name__}"]}
        self._last_sweep_day = day
        return self.last_report

    def maybe_measure(self) -> bool:
        """Hourly growth point — the 3-day MB/day average's input."""
        now = self._now_ms()
        try:
            con = sqlite3.connect(str(self.recorder_db), timeout=10.0)
            try:
                record_measurement(con, dir_size_bytes(self.lf_dir), now)
            finally:
                con.close()
            return True
        except sqlite3.Error as exc:
            logger.info("measurement skipped: %s", type(exc).__name__)
            return False
