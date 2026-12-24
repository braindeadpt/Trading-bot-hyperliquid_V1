"""Liquidate.Fun data diet tests — owner directive 2026-12-19 item 2.

Pinned behaviors:
- retention deletes raw LF samples > 7d and lf_m5_steps > 14d ONLY;
- retention NEVER touches specs / agent changes / decisions / trades /
  NAV / backtest metrics;
- web text is never persisted in lf_m5_steps (url + sha256 + ≤1KB excerpt);
- other excerpts ≤ 1 KB;
- 90% of the 500 MB cap blocks M5 research ONLY — trading unaffected;
- MB/day is a measured 3-day average, None ('a medir') before 2 points.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
from pathlib import Path

import pytest

from src.research.liquidatefun.recorder import _SCHEMA as RECORDER_SCHEMA
from src.research.liquidatefun import retention as ret
from src.research.liquidatefun.retention import (
    ALERT_FRACTION, BLOCK_RESEARCH_FRACTION, CAP_BYTES, RetentionScheduler,
    mb_per_day, record_measurement, run_retention, storage_state,
)
from src.research.liquidatefun.m5.store import M5Store
from src.research.liquidatefun.m5.research import persisted_tool_excerpt

pytestmark = pytest.mark.unit

HOUR_MS = 3_600_000
DAY_MS = 86_400_000
T0 = 1_766_000_000_000  # fixed reference, irrelevant which instant


def make_recorder_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.executescript(RECORDER_SCHEMA)
    con.commit()
    return con


@pytest.fixture()
def world(tmp_path):
    lf_dir = tmp_path / "liquidatefun"
    lf_dir.mkdir()
    (lf_dir / "m5").mkdir()
    rec_path = lf_dir / "recorder.db"
    m5_path = lf_dir / "m5" / "m5.db"
    rec = make_recorder_db(rec_path)
    store = M5Store(db_path=m5_path)
    yield {"lf_dir": lf_dir, "rec": rec, "rec_path": rec_path,
           "store": store, "m5_path": m5_path, "tmp": tmp_path}
    rec.close()
    store.close()


def insert_raw_sample(rec, ts_ms, day, endpoint="snapshot", coin="BTC"):
    rec.execute(
        "INSERT OR IGNORE INTO raw_samples (day, endpoint, coin, ts_fetch_ms, payload_zlib)"
        " VALUES (?,?,?,?,?)", (day, endpoint, coin, ts_ms, b"\x78\x9c"))
    rec.commit()


class TestSweepScope:
    def test_raw_samples_older_than_7d_deleted_newer_kept(self, world):
        rec = world["rec"]
        now = T0
        insert_raw_sample(rec, T0 - 8 * DAY_MS, "2026-12-01")   # expired
        insert_raw_sample(rec, T0 - 6 * DAY_MS, "2026-12-03")   # inside keep
        insert_raw_sample(rec, T0 - 1000, "2026-12-09")         # fresh
        rep = run_retention(world["rec_path"], world["m5_path"], world["lf_dir"], now)
        assert rep["deleted"]["raw_samples"] == 1
        left = rec.execute("SELECT COUNT(*) FROM raw_samples").fetchone()[0]
        assert left == 2

    def test_steps_older_than_14d_deleted_newer_kept(self, world):
        store = world["store"]
        now = T0
        store.insert_session("s-old", "scheduled", T0 - 20 * DAY_MS)
        store.insert_step("s-old", 1, T0 - 15 * DAY_MS, "tool", tool_name="web_fetch",
                          tool_result_excerpt="old")
        store.insert_step("s-old", 2, T0 - 13 * DAY_MS, "tool", tool_name="read_doc",
                          tool_result_excerpt="recent")
        store.insert_step("s-old", 3, T0 - 1000, "tool", tool_name="read_doc",
                          tool_result_excerpt="fresh")
        rep = run_retention(world["rec_path"], world["m5_path"], world["lf_dir"], now)
        assert rep["deleted"]["lf_m5_steps"] == 1  # only the 15-day-old row
        rows = store.connect().execute(
            "SELECT tool_result_excerpt FROM lf_m5_steps ORDER BY step_n").fetchall()
        assert [r[0] for r in rows] == ["recent", "fresh"]

    def test_permanent_tables_never_touched(self, world):
        """The permanent memory — specs, changes, sessions, backtests, meta —
        survives a sweep even when far older than any retention horizon."""
        store = world["store"]
        old = T0 - 365 * DAY_MS  # a year old — far beyond every cutoff
        store.insert_spec("sha1", "{}", "spec-a", "active", old, "s-1",
                          "j" * 50, "[]", "{}", "{}")
        store.insert_session("s-1", "startup", old)
        store.finish_session("s-1", old + 1000, "spec_proposed", 5, 0.01, 10, 5)
        store.insert_change(old, None, "sha1", "{}", "j", "[]", "{}", "{}",
                            1.0, 10000.0, "spec-a", "s-1")
        store.connect().execute(
            "INSERT INTO lf_m5_backtests (backtest_id, ts_ms, session_uuid, spec_sha256,"
            " window_start_ms, window_end_ms, metrics_json) VALUES (?,?,?,?,?,?,?)",
            ("bt-1", old, "s-1", "sha1", old, old + 1000, "{}"))
        store.meta_set("final_benchmark", "{}")
        store.connect().commit()
        rep = run_retention(world["rec_path"], world["m5_path"], world["lf_dir"], T0)
        assert rep["errors"] == []
        assert store.connect().execute("SELECT COUNT(*) FROM lf_m5_specs").fetchone()[0] == 1
        assert store.connect().execute("SELECT COUNT(*) FROM lf_agent_changes").fetchone()[0] == 1
        assert store.connect().execute("SELECT COUNT(*) FROM lf_m5_sessions").fetchone()[0] == 1
        assert store.connect().execute("SELECT COUNT(*) FROM lf_m5_backtests").fetchone()[0] == 1
        assert store.meta_get("final_benchmark") == "{}"
        # the delete paths name ONLY the two directed tables — construction-level proof
        src = inspect.getsource(ret)
        for forbidden in ("DELETE FROM lf_m5_specs", "DELETE FROM lf_agent_changes",
                          "DELETE FROM lf_m5_sessions", "DELETE FROM lf_m5_backtests",
                          "DELETE FROM lf_trades", "DELETE FROM lf_positions",
                          "DELETE FROM lf_nav", "DELETE FROM lf_decisions",
                          "DELETE FROM signals", "DELETE FROM snapshot_cycles",
                          "DELETE FROM hl_orders_cycles", "DELETE FROM carry_cycles"):
            assert forbidden not in src, forbidden

    def test_vacuum_runs_and_report_is_complete(self, world):
        # m5.db is lazy-created on first write — nothing to vacuum before that
        world["store"].insert_session("s-v", "startup", T0 - 1000)
        rep = run_retention(world["rec_path"], world["m5_path"], world["lf_dir"], T0)
        assert "recorder.db" in rep["vacuumed"]
        assert "m5.db" in rep["vacuumed"]
        assert "storage" in rep


class TestStorageCap:
    def test_thresholds(self, world):
        st = storage_state(world["lf_dir"], T0)
        assert st["alert"] is False and st["block_research"] is False
        # exactly at 70% — alert but research still open
        big = world["lf_dir"] / "blob.bin"
        big.write_bytes(b"x" * int(CAP_BYTES * ALERT_FRACTION))
        st = storage_state(world["lf_dir"], T0)
        assert st["alert"] is True
        assert st["block_research"] is False
        # past 90% — research blocked
        big.write_bytes(b"x" * int(CAP_BYTES * BLOCK_RESEARCH_FRACTION + 1))
        st = storage_state(world["lf_dir"], T0)
        assert st["alert"] is True and st["block_research"] is True
        assert st["pct"] >= 90.0
        big.unlink()

    def test_missing_dir_is_zero_not_crash(self, tmp_path):
        # a liquidatefun dir that does not exist yet (first boot) measures
        # zero — but a path not NAMED liquidatefun is a wrong tree and raises
        st = storage_state(tmp_path / "liquidatefun", T0)
        assert st["total_bytes"] == 0 and st["alert"] is False


class TestMeasurements:
    def test_mb_per_day_needs_two_points(self, world):
        con = sqlite3.connect(str(world["rec_path"]))
        record_measurement(con, 100_000_000, T0)
        assert mb_per_day(con, T0 + HOUR_MS) is None  # 'a medir'
        record_measurement(con, 150_000_000, T0 + HOUR_MS)
        rate = mb_per_day(con, T0 + 2 * HOUR_MS)
        # +50 MB in one hour → 1200 MB/day
        assert rate == pytest.approx(1200.0, abs=0.5)
        con.close()

    def test_measure_dedupes_within_the_hour(self, world):
        con = sqlite3.connect(str(world["rec_path"]))
        record_measurement(con, 1, T0)
        record_measurement(con, 2, T0 + 60_000)  # 1 minute later — same hour slot
        n = con.execute("SELECT COUNT(*) FROM storage_measurements").fetchone()[0]
        assert n == 1
        con.close()

    def test_scheduler_fires_once_per_day_after_0330(self, world):
        clock = {"t": T0}
        sched = RetentionScheduler(world["rec_path"], world["lf_dir"],
                                   world["m5_path"], now_ms=lambda: clock["t"])
        from datetime import datetime, timezone, timedelta
        base = datetime.fromtimestamp(T0 / 1000, tz=timezone.utc)
        # place the clock at 03:31 UTC of a day
        sweep_dt = base.replace(hour=3, minute=31, second=0, microsecond=0)
        clock["t"] = int(sweep_dt.timestamp() * 1000)
        rep1 = sched.maybe_run_daily()
        assert rep1 is not None
        assert sched.maybe_run_daily() is None  # same day — no second sweep
        clock["t"] += 5 * HOUR_MS  # still the same day
        assert sched.maybe_run_daily() is None
        clock["t"] += DAY_MS  # next day, again past 03:30
        assert sched.maybe_run_daily() is not None
        # before 03:30 nothing fires
        early = (sweep_dt + timedelta(days=2)).replace(hour=3, minute=29)
        clock["t"] = int(early.timestamp() * 1000)
        assert sched.maybe_run_daily() is None


class TestStepDiet:
    def test_web_text_never_persisted(self):
        """The pinned guarantee: a web_fetch step row carries url + sha256 +
        a ≤1KB excerpt — never the fetched text itself."""
        secret = "SECRETWEBTEXT" * 200  # > 1 KB of distinctive content
        result = {"ok": True, "url": "https://arxiv.org/abs/1", "host": "arxiv.org",
                  "bytes": len(secret), "redirects": 0, "truncated": True,
                  "UNTRUSTED_WEB_CONTENT_NOT_INSTRUCTIONS": secret}
        row = persisted_tool_excerpt("web_fetch", result)
        parsed = json.loads(row)
        assert parsed["url"] == "https://arxiv.org/abs/1"
        assert parsed["text_sha256"] is not None
        assert parsed["text_sha256"] == hashlib.sha256(secret.encode()).hexdigest()
        assert len(parsed["excerpt"]) <= 1024
        # the full text is NOT in the row — only the head excerpt survives
        assert secret not in row
        assert len(parsed["excerpt"]) < len(secret)

    def test_other_excerpts_capped_1kb(self):
        big = {"data": "y" * 5000, "ok": True}
        row = persisted_tool_excerpt("read_doc", big)
        assert len(row) <= 1024 + 20  # cap + truncation marker slack

    def test_error_result_has_no_sha_but_still_slim(self):
        result = {"ok": False, "cause": "domain_not_allowed"}
        row = persisted_tool_excerpt("web_fetch", result)
        parsed = json.loads(row)
        assert parsed["text_sha256"] is None
        assert parsed["cause"] == "domain_not_allowed"


class TestCollectionCardStorage:
    def test_storage_fragment_in_payload(self, world, monkeypatch):
        """Card shows total dir size, measured 3-day MB/day and % of cap —
        and degrades to 'a medir' before two measurements exist."""
        import src.research.paper_trades as pt
        monkeypatch.setattr(pt, "_LF_DIR", world["lf_dir"])
        # seed two hourly measurements: +10 MB in one hour → 240 MB/day
        con = sqlite3.connect(str(world["rec_path"]))
        record_measurement(con, 100_000_000, T0 - HOUR_MS)
        record_measurement(con, 110_000_000, T0)
        con.close()
        payload = pt.build_liquidatefun_payload(T0)
        st = payload["storage"]
        assert st["cap_bytes"] == CAP_BYTES
        assert st["total_bytes"] > 0
        assert st["pct"] < 1.0  # tiny test dir
        assert st["alert"] is False and st["block_research"] is False
        assert st["mb_per_day"] == pytest.approx(240.0, abs=0.5)
        assert st["mb_per_day_state"] == "medido"

    def test_storage_fragment_measuring_without_points(self, world, monkeypatch):
        import src.research.paper_trades as pt
        monkeypatch.setattr(pt, "_LF_DIR", world["lf_dir"])
        payload = pt.build_liquidatefun_payload(T0)
        st = payload["storage"]
        assert st["mb_per_day"] is None
        assert st["mb_per_day_state"] == "a medir"
        assert st["total_bytes"] > 0  # size is still truthful


# ---------------------------------------------------------------------------
# foreign bytes + measurement-root guard — incident 2026-12-22: a 9.5 GB
# manual pre-emenda database snapshot (snap3/) inside data/liquidatefun
# pushed the measured tree over 90% of cap and blocked M5 research even
# though the experiment itself only owned ~48 MB.
# ---------------------------------------------------------------------------

def test_measurement_root_must_be_liquidatefun(tmp_path):
    """If the path resolves to anything not named 'liquidatefun' — a mount
    shift pointing at data/ or research/, a refactor passing the parent —
    the measurement must fail loudly, never measure the wrong tree."""
    from src.research.liquidatefun.retention import StoragePathError, resolve_lf_dir
    wrong = tmp_path / "data"
    wrong.mkdir()
    with pytest.raises(StoragePathError):
        resolve_lf_dir(wrong)
    with pytest.raises(StoragePathError):
        resolve_lf_dir(tmp_path)  # parent of the tree is not the tree
    right = tmp_path / "liquidatefun"
    right.mkdir()
    assert resolve_lf_dir(right) == right.resolve()


def test_measurement_root_guard_applies_inside_storage_state(tmp_path):
    """storage_state raises rather than reporting numbers for a wrong tree."""
    from src.research.liquidatefun.retention import StoragePathError
    wrong = tmp_path / "research"
    wrong.mkdir()
    with pytest.raises(StoragePathError):
        storage_state(wrong)


def test_foreign_subdir_excluded_from_cap_but_reported(world):
    """The incident itself: a heavy foreign snapshot dir inside the tree
    must not move the cap — and must never be invisible either."""
    lf = world["lf_dir"]
    (lf / "recorder.db").write_bytes(b"x" * 1000)
    snap = lf / "snap3"
    snap.mkdir()
    (snap / "hyperliquid.db").write_bytes(b"x" * (CAP_BYTES + 1))
    state = storage_state(lf)
    assert state["block_research"] is False       # foreign bytes do not block
    assert state["alert"] is False
    assert state["total_bytes"] < CAP_BYTES       # owned bytes only
    assert state["foreign_bytes"] > CAP_BYTES     # …but the foreign mass shows
    assert any(item.startswith("snap3/") for item in state["foreign_items"])


def test_owned_subdirs_count_toward_cap(world):
    """m5/ (and probe/ calibration/) are experiment-owned — they count."""
    from src.research.liquidatefun.retention import lf_storage_bytes
    lf = world["lf_dir"]
    payload = b"x" * 5000
    (lf / "m5" / "big.bin").write_bytes(payload)
    sizes = lf_storage_bytes(lf)
    assert sizes["owned_bytes"] >= 5000
    assert sizes["foreign_bytes"] == 0


def test_cap_still_blocks_on_owned_bytes(world):
    """The guard must not weaken the diet: experiment-owned bytes past 90%
    still block research exactly as the directive says."""
    lf = world["lf_dir"]
    (lf / "recorder.db").write_bytes(b"x" * int(CAP_BYTES * 0.95))
    state = storage_state(lf)
    assert state["block_research"] is True


def test_storage_blocked_fail_closed_on_path_error(tmp_path):
    """M5 research pauses (fail-closed) when the measurement root is broken —
    never crashes the daemon, never silently investigates unmeasured."""
    from src.research.liquidatefun.m5.store import M5Store
    from src.research.liquidatefun.m5.research import ResearchLoop
    store = M5Store(db_path=tmp_path / "liquidatefun" / "m5" / "m5.db")
    # recorder_db whose parent is NOT named liquidatefun
    wrong_recorder = tmp_path / "data" / "recorder.db"
    loop = ResearchLoop.__new__(ResearchLoop)
    loop.store = store
    loop.recorder_db = wrong_recorder
    state = loop.storage_blocked()
    assert state["block_research"] is True
    assert state["cause"] == "storage_path_error"
    store.close()


def test_startup_done_survives_step_retention(world):
    """startup_done is harvested into permanent meta before lf_m5_steps older
    than 14 days are deleted; cleanup must never re-open the startup session."""
    from src.research.liquidatefun.m5.research import ResearchLoop

    store = world["store"]
    old = T0 - 20 * DAY_MS
    store.insert_session("startup-old", "startup", old)
    step = 1
    for doc in ("strategy_audit", "research_backlog", "agents_md", "prereg"):
        store.insert_step(
            "startup-old", step, old + step * 1000, "tool", tool_name="read_doc",
            tool_args_json=json.dumps({"name": doc}),
            tool_result_excerpt='{"ok": true}')
        step += 1
    for tag in ("pitfalls", "checklist"):
        store.insert_step(
            "startup-old", step, old + step * 1000, "tool", tool_name="web_fetch",
            tool_args_json=json.dumps({
                "url": f"https://raw.githubusercontent.com/RitOnchain/awesome-claude-trading/main/backtesting/{tag}.md"}),
            tool_result_excerpt='{"ok": true}')
        step += 1
    loop = ResearchLoop.__new__(ResearchLoop)
    loop.store = store
    assert loop.startup_done() is True

    rep = run_retention(world["rec_path"], world["m5_path"], world["lf_dir"], T0)

    assert rep["deleted"]["lf_m5_steps"] == 6
    assert store.connect().execute("SELECT COUNT(*) FROM lf_m5_steps").fetchone()[0] == 0
    assert loop.startup_done() is True


class TestM6Retention:
    def test_m6_metrics_older_than_7d_deleted_newer_kept(self, world):
        from src.research.liquidatefun.m6.store import M6Store
        m6_dir = world["lf_dir"] / "m6"
        m6_dir.mkdir(exist_ok=True)
        m6_path = m6_dir / "m6.db"
        store = M6Store(m6_path)
        store.insert_metric(ts_ms=T0 - 8 * DAY_MS, coin="BTC", mid=1.0)
        store.insert_metric(ts_ms=T0 - 6 * DAY_MS, coin="BTC", mid=1.0)
        store.insert_metric(ts_ms=T0 - 1000, coin="BTC", mid=1.0)
        rep = run_retention(world["rec_path"], world["m5_path"], world["lf_dir"], T0,
                            m6_db=m6_path)
        assert rep["deleted"]["lf_m6_metrics_minute"] == 1
        n = store.connect().execute("SELECT COUNT(*) FROM lf_m6_metrics_minute").fetchone()[0]
        assert n == 2
        assert "m6.db" in rep["vacuumed"]
        store.close()

    def test_m6_decision_packages_slimmed_after_14d_but_evidence_stays(self, world):
        from src.research.liquidatefun.m6.store import M6Store
        m6_dir = world["lf_dir"] / "m6"
        m6_dir.mkdir(exist_ok=True)
        m6_path = m6_dir / "m6.db"
        store = M6Store(m6_path)
        old_id = store.insert_decision(
            ts_ms=T0 - 15 * DAY_MS, kind="regular", decision_key="old",
            day="2026-01-01", agent_version="v", input_hash="hash-old",
            input_payload={"secret": "x" * 5000}, raw_response={"raw": "big"},
            final_actions={"BTC": {"action": "wait", "reason": "keep me"}},
            decision_status="decided", cost_usd=0.01, call_attempted=1,
            reasoning="large reasoning")
        new_id = store.insert_decision(
            ts_ms=T0 - 1000, kind="regular", decision_key="new",
            day="2026-01-02", agent_version="v", input_hash="hash-new",
            input_payload={"fresh": True}, raw_response={"raw": "fresh"},
            final_actions={"BTC": {"action": "wait", "reason": "fresh"}},
            decision_status="decided", cost_usd=0.01, call_attempted=1,
            reasoning="fresh reasoning")
        rep = run_retention(world["rec_path"], world["m5_path"], world["lf_dir"], T0,
                            m6_db=m6_path)
        assert rep["deleted"]["lf_m6_decision_packages"] == 1
        old = store.connect().execute(
            "SELECT * FROM lf_m6_decisions WHERE id=?", (old_id,)).fetchone()
        new = store.connect().execute(
            "SELECT * FROM lf_m6_decisions WHERE id=?", (new_id,)).fetchone()
        assert old["input_zlib"] is None
        assert old["raw_response_json"] is None
        assert old["reasoning"] is None
        assert old["input_hash"] == "hash-old"
        assert old["cost_usd"] == pytest.approx(0.01)
        assert "keep me" in old["final_actions_json"]
        assert new["input_zlib"] is not None
        assert new["raw_response_json"] is not None
        store.close()

    def test_m6_subdirectory_counts_as_lf_owned_storage(self, tmp_path):
        lf = tmp_path / "liquidatefun"
        (lf / "m6").mkdir(parents=True)
        (lf / "m6" / "blob.bin").write_bytes(b"x" * 1000)
        sizes = ret.lf_storage_bytes(lf)
        assert sizes["owned_bytes"] >= 1000
        assert sizes["foreign_bytes"] == 0

    def test_m6_100mb_own_cap_trims_oldest_metrics_never_evidence(self, world, monkeypatch):
        """Spec §10: m6 has its own 100 MB cap inside the experiment's 500 MB.
        Enforcement trims the oldest minute metrics (ephemeral by design) and
        never touches decisions/events/evidence."""
        from src.research.liquidatefun.m6.store import M6Store
        m6_dir = world["lf_dir"] / "m6"
        m6_dir.mkdir(exist_ok=True)
        m6_path = m6_dir / "m6.db"
        store = M6Store(m6_path)
        # recent metrics — inside the 7d window, so time-based sweep keeps them
        for i in range(50):
            store.insert_metric(ts_ms=T0 - i * 60_000 - 1000, coin="BTC", mid=1.0)
        dec_id = store.insert_decision(
            ts_ms=T0 - 1000, kind="regular", decision_key="k1", day="2026-01-02",
            agent_version="v", input_hash="h", input_payload={"a": 1},
            raw_response=None, final_actions={"BTC": {"action": "wait"}},
            decision_status="decided", cost_usd=0.001, call_attempted=1)
        ev_id = store.insert_event(T0 - 1000, "BTC", "multi_p99", {}, status="triggered")
        store.close()

        # force the cap to nearly zero so enforcement triggers on any content
        monkeypatch.setattr(ret, "M6_CAP_BYTES", 1)
        rep = run_retention(world["rec_path"], world["m5_path"], world["lf_dir"], T0,
                            m6_db=m6_path)
        assert rep["deleted"]["lf_m6_cap_metrics"] >= 1
        con = sqlite3.connect(str(m6_path))
        try:
            n_metrics = con.execute("SELECT COUNT(*) FROM lf_m6_metrics_minute").fetchone()[0]
            n_dec = con.execute("SELECT COUNT(*) FROM lf_m6_decisions").fetchone()[0]
            n_ev = con.execute("SELECT COUNT(*) FROM lf_m6_events").fetchone()[0]
        finally:
            con.close()
        assert n_metrics < 50           # trimmed
        assert n_dec == 1               # evidence never trimmed
        assert n_ev == 1                # events never trimmed
        assert rep.get("m6_over_cap") is True or rep["deleted"]["lf_m6_cap_metrics"] > 0


class TestM6HlRequestsRetention:
    """PR #62 owner audit point 6 — lf_m6_hl_requests rows are ephemeral
    request accounting: 7-day retention, same as minute metrics."""

    def test_hl_requests_older_than_7d_deleted_newer_kept(self, world):
        from src.research.liquidatefun.m6.store import M6Store
        m6_dir = world["lf_dir"] / "m6"
        m6_dir.mkdir(exist_ok=True)
        m6_path = m6_dir / "m6.db"
        store = M6Store(m6_path)
        store.record_hl_request(T0 - 8 * DAY_MS, "l2Book", "BTC", "ok", 100, 2.0)
        store.record_hl_request(T0 - 6 * DAY_MS, "l2Book", "BTC", "ok", 100, 2.0)
        store.record_hl_request(T0 - 1000, "allMids", None, "ok", 50, 1.0)
        rep = run_retention(world["rec_path"], world["m5_path"], world["lf_dir"], T0,
                            m6_db=m6_path)
        assert rep["deleted"]["lf_m6_hl_requests"] == 1
        n = store.connect().execute(
            "SELECT COUNT(*) FROM lf_m6_hl_requests").fetchone()[0]
        assert n == 2
        store.close()


class TestSweepM6LfContextRetention:
    """Spec Emenda 2.E — m6.db keeps only the compact LF extracts, 7-day
    retention, inside the 100 MB cap."""

    def _store(self, world):
        from src.research.liquidatefun.m6.store import M6Store
        m6_dir = world["lf_dir"] / "m6"
        m6_dir.mkdir(exist_ok=True)
        m6_path = m6_dir / "m6.db"
        return M6Store(m6_path), m6_path

    def test_lf_context_older_than_7d_deleted_newer_kept(self, world):
        store, m6_path = self._store(world)
        extract = {"rows": [{"title": "invented"}]}
        store.insert_lf_context(T0 - 8 * DAY_MS, "news", "", "x", extract)
        store.insert_lf_context(T0 - 6 * DAY_MS, "news", "", "x", extract)
        store.insert_lf_context(T0 - 1000, "context", "BTC", "x", {"figures": []})
        rep = run_retention(world["rec_path"], world["m5_path"], world["lf_dir"], T0,
                            m6_db=m6_path)
        assert rep["deleted"]["lf_m6_lf_context"] == 1
        n = store.connect().execute(
            "SELECT COUNT(*) FROM lf_m6_lf_context").fetchone()[0]
        assert n == 2
        store.close()

