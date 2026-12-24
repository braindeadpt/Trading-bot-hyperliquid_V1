"""Unit tests for src/research/research_watchdog_status.py.

Verifies the dashboard payload shapes all three watchdogs (bias, flush,
IV gate shadow) and keeps their thresholds consistent with the scripts
they report on.
"""

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.research import research_watchdog_status as wd  # noqa: E402


def write_cadence_artifact(monkeypatch, tmp_path, report):
    """Persist *report* as the supervisor's latest-scan artifact and point the
    diagnostic module's LATEST_PATH at it."""
    import json as _json

    import scripts.research.feed_cadence_diagnostic as diag
    artifact = tmp_path / "feed_cadence_latest.json"
    artifact.write_text(_json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(diag, "LATEST_PATH", artifact)
    return artifact


@pytest.fixture
def _stub_metrics(monkeypatch, tmp_path):
    """Deterministic metric/state inputs — no live DB reads."""
    monkeypatch.setattr(
        wd, "bias_date_count",
        lambda: (15, 7000, 100, 200),
    )
    monkeypatch.setattr(
        wd, "real_span_days",
        lambda: (12.3, 10000),
    )
    monkeypatch.setattr(
        wd, "run_iv_comparison",
        lambda: {
            "slices": {
                "high_iv": {"n": 3, "n_closed": 3, "n_open": 0,
                             "net_pnl_usd": 12.0, "win_rate": 0.67,
                             "avg_pnl_usd": 4.0, "median_pnl_usd": 3.0,
                             "best_usd": 9.0, "worst_usd": 0.5},
                "low_iv": {"n": 4, "n_closed": 4, "n_open": 0,
                            "net_pnl_usd": -8.0, "win_rate": 0.25,
                            "avg_pnl_usd": -2.0, "median_pnl_usd": -1.5,
                            "best_usd": 2.0, "worst_usd": -7.0},
                "unknown": {"n": 0, "n_closed": 0, "n_open": 0,
                             "net_pnl_usd": 0.0, "win_rate": None,
                             "avg_pnl_usd": None, "median_pnl_usd": None,
                             "best_usd": None, "worst_usd": None},
            },
        },
    )
    monkeypatch.setattr(
        wd, "load_shared_state",
        lambda: {
            "top_trader_bias": {"triggered": False, "runs": []},
            "liquidation_flush": {
                "triggered": True,
                "runs": [{"ts": "2026-08-13T00:00:00", "verdict": "INCONCLUSIVE — marginal"}],
            },
            "iv_gate_shadow": {
                "triggered": False,
                "runs": [{"ts": "2026-08-13T01:00:00", "verdict": "INCONCLUSIVE"}],
            },
            "feed_age_creep": {
                "triggered": True,
                "runs": [{"ts": "2026-08-13T02:00:00", "verdict": "CREEP DETECTED",
                           "feed": "liquidation_okx"}],
                "feeds_alerted": {"liquidation_okx": 1},
            },
            "feed_cadence": {
                "triggered": True,
                "runs": [{"ts": "2026-08-13T03:00:00", "verdict": "DEGRADING",
                           "feed": "liquidation_okx"}],
                "feeds_alerted": {"liquidation_okx": 1},
            },
        },
    )
    monkeypatch.setattr(wd, "resolve_creep_contracts",
                        lambda: {"funding_hl": 3600.0, "liquidation_okx": 21600.0})
    monkeypatch.setattr(
        wd, "detect_creeping_age",
        lambda contracts: {
            "liquidation_okx": {
                "creeping": True,
                "days": 5,
                "first_max_age_sec": 600.0,
                "last_max_age_sec": 2100.0,
                "growth_sec": 1500.0,
                "growth_frac": 0.417,
                "last_day_start_ms": 1_752_000_000_000,
            }
        },
    )
    # Overnight watchdog: the wrapper's status builder is stubbed — the
    # dashboard payload must never run the runner or depend on cron state.
    monkeypatch.setattr(
        wd, "build_nightly_status",
        lambda: {
            "generated_ms": 1_752_000_000_000,
            "next_ready": {"family": "vwap_thresholds", "windows": 4,
                           "k_floor_ok": True},
            "last_session": {"family": "vwap_thresholds", "returncode": 0,
                             "verdicts": ["DISCARD", "KEEP"],
                             "started": "2026-09-09 02:00 UTC",
                             "duration_s": 42.0},
            "recent_sessions": [
                {"family": "vwap_thresholds", "verdicts": ["DISCARD"]},
                {"family": "flush_fade", "verdicts": ["DISCARD"]},
            ],
            "ledger_path": "data/research/OVERNIGHT_RESEARCH_LOG.md",
            "reason": "",
        },
    )
    # The cadence watchdog renders the supervisor's persisted artifact —
    # point LATEST_PATH at a tmp fixture copy. It must never re-scan live.
    write_cadence_artifact(monkeypatch, tmp_path, {
        "now_ms": 1_752_000_000_000,
        "feeds": {
            "liquidation_okx": {
                "status": "DEGRADING",
                "hist_p95_sec": 30.0,
                "hist_p99_sec": 45.0,
                "recent_median_sec": 600.0,
                "recent_p95_sec": 900.0,
                "latest_gap_sec": 650.0,
                "trend_sec_per_gap": 8.0,
            }
        },
    })


def _by_id(payload):
    return {w.get("id"): w for w in payload["watchdogs"]}


def test_six_watchdogs_present(_stub_metrics):
    payload = wd.build_research_watchdogs_payload()
    by_id = _by_id(payload)
    assert set(by_id) == {
        "top_trader_bias", "liquidation_flush", "iv_gate_shadow",
        "feed_age_creep", "feed_cadence", "overnight_session",
    }
    assert payload["generated_ms"] > 0


def test_overnight_watchdog_payload(_stub_metrics, monkeypatch):
    by_id = _by_id(wd.build_research_watchdogs_payload())
    ov = by_id["overnight_session"]
    # The stub's build_nightly_status returns a session with one KEEP →
    # triggered green, recent sessions counted, ledger path exposed.
    assert ov["unit"] == "sessions"
    assert ov["current"] == 2
    assert ov["target"] == 5
    assert ov["triggered"] is True
    assert ov["report_path"] == "data/research/OVERNIGHT_RESEARCH_LOG.md"
    assert ov["next_ready"]["family"] == "vwap_thresholds"
    assert ov["last_session"]["returncode"] == 0


def test_bias_progress_and_trigger(_stub_metrics):
    by_id = _by_id(wd.build_research_watchdogs_payload())
    bias = by_id["top_trader_bias"]
    assert bias["current"] == 15
    assert bias["target"] == 20
    assert bias["progress_pct"] == 75.0
    assert bias["samples"] == 7000
    assert bias["triggered"] is False
    assert bias["last_run"] is None
    assert bias["unit"] == "datas"


def test_flush_progress_and_trigger(_stub_metrics):
    by_id = _by_id(wd.build_research_watchdogs_payload())
    flush = by_id["liquidation_flush"]
    assert flush["current"] == 12.3
    assert flush["target"] == 30
    assert flush["progress_pct"] == 41.0
    assert flush["samples"] == 10000
    assert flush["triggered"] is True
    assert flush["last_run"]["verdict"] == "INCONCLUSIVE — marginal"
    assert flush["unit"] == "dias"


def test_progress_clamped_at_100(_stub_metrics, monkeypatch):
    monkeypatch.setattr(wd, "bias_date_count", lambda: (50, 7000, 100, 200))
    by_id = _by_id(wd.build_research_watchdogs_payload())
    assert by_id["top_trader_bias"]["progress_pct"] == 100.0


def test_thresholds_match_scripts():
    from scripts.research.top_trader_bias_recheck import TARGET_DATES
    from scripts.research.liquidation_flush_recheck import TARGET_DAYS
    from scripts.research.iv_gate_shadow_recheck import TARGET_CLOSED

    assert wd.BIAS_TARGET_DATES == TARGET_DATES == 20
    assert wd.FLUSH_TARGET_DAYS == TARGET_DAYS == 30
    assert wd.IV_TARGET_CLOSED == TARGET_CLOSED == 30


def test_iv_gate_progress_and_trigger(_stub_metrics):
    by_id = _by_id(wd.build_research_watchdogs_payload())
    iv = by_id["iv_gate_shadow"]
    assert iv["current"] == 7
    assert iv["target"] == 30
    assert iv["progress_pct"] == pytest.approx(23.3, abs=0.1)
    assert iv["samples"] == 7  # n_high + n_low
    assert iv["triggered"] is False
    assert iv["last_run"]["verdict"] == "INCONCLUSIVE"
    assert iv["unit"] == "trades"
    assert iv["report_path"] == "docs/archive/IV_GATE_SHADOW_RECHECK_RESULT.md"


def test_iv_gate_projected_decision_before_trigger(_stub_metrics):
    """The panel projects PROMOTE/REJECT from the CURRENT slices before the
    n>=30 trigger fires — high_iv +12.00 / low_iv -8.00 points to PROMOTE,
    flagged provisional (n=7 < 30)."""
    by_id = _by_id(wd.build_research_watchdogs_payload())
    iv = by_id["iv_gate_shadow"]
    proj = iv["projected"]
    assert proj["status"] == "PROMOTE"
    assert proj["provisional"] is True
    assert proj["n_closed"] == 7
    assert proj["high_net_usd"] == 12.0
    assert proj["low_net_usd"] == -8.0
    assert "high_iv" in proj["detail"] and "low_iv" in proj["detail"]


def test_iv_gate_projected_reject(_stub_metrics, monkeypatch):
    """Slices that do not confirm the backtest direction project REJECT."""
    monkeypatch.setattr(
        wd, "run_iv_comparison",
        lambda: {
            "slices": {
                "high_iv": {"n": 10, "n_closed": 10, "n_open": 0,
                             "net_pnl_usd": -5.0, "win_rate": 0.2,
                             "avg_pnl_usd": -0.5, "median_pnl_usd": -1.0,
                             "best_usd": 2.0, "worst_usd": -6.0},
                "low_iv": {"n": 10, "n_closed": 10, "n_open": 0,
                            "net_pnl_usd": 9.0, "win_rate": 0.6,
                            "avg_pnl_usd": 0.9, "median_pnl_usd": 1.0,
                            "best_usd": 4.0, "worst_usd": -1.0},
                "unknown": {"n": 0, "n_closed": 0, "n_open": 0,
                             "net_pnl_usd": 0.0, "win_rate": None,
                             "avg_pnl_usd": None, "median_pnl_usd": None,
                             "best_usd": None, "worst_usd": None},
            },
        },
    )
    by_id = _by_id(wd.build_research_watchdogs_payload())
    proj = by_id["iv_gate_shadow"]["projected"]
    assert proj["status"] == "REJECT"
    assert proj["provisional"] is True
    assert proj["n_closed"] == 20


def test_iv_gate_projected_na_on_broken_db(_stub_metrics, monkeypatch):
    """A broken comparison report degrades to an N/A projection, never an error."""
    monkeypatch.setattr(wd, "run_iv_comparison", lambda: None)
    by_id = _by_id(wd.build_research_watchdogs_payload())
    iv = by_id["iv_gate_shadow"]
    assert iv["projected"]["status"] == "N/A"
    assert iv["current"] == 0
    assert iv["progress_pct"] == 0.0
    # the N/A branch still carries a clean (not-flagged) concentration
    assert iv["concentration"]["flagged"] is False


def _slice_stats(n_closed, net=0.0):
    return {
        "n": n_closed, "n_closed": n_closed, "n_open": 0,
        "net_pnl_usd": net, "win_rate": 0.5,
        "avg_pnl_usd": net / max(1, n_closed),
        "median_pnl_usd": net / max(1, n_closed),
        "best_usd": net, "worst_usd": -net,
    }


def test_iv_gate_projection_carries_concentration_caveat(_stub_metrics, monkeypatch):
    """A sample dominated by one strategy flags the projection yellow
    (concentration_caveat) — the panel's amber marker on the verdict."""
    report = {
        "slices": {
            "high_iv": _slice_stats(24, 10.0),
            "low_iv": _slice_stats(10, -5.0),
            "unknown": _slice_stats(0, 0.0),
        },
        "per_strategy": {
            "high_iv": {"BreakoutVB": _slice_stats(22, 9.0),
                        "VWAP": _slice_stats(2, 1.0)},
            "low_iv": {"BreakoutVB": _slice_stats(8, -4.0),
                       "VWAP": _slice_stats(2, -1.0)},
        },
        "per_symbol": {
            "high_iv": {"BTC": _slice_stats(20, 8.0), "ETH": _slice_stats(4, 2.0)},
            "low_iv": {"BTC": _slice_stats(6, -3.0), "ETH": _slice_stats(4, -2.0)},
        },
    }
    monkeypatch.setattr(wd, "run_iv_comparison", lambda: report)
    by_id = _by_id(wd.build_research_watchdogs_payload())
    iv = by_id["iv_gate_shadow"]
    proj = iv["projected"]
    assert proj["concentration_caveat"] is True
    assert "Concentração" in proj["detail"]
    assert "BreakoutVB" in proj["detail"]
    assert iv["concentration"]["flagged"] is True
    assert iv["concentration"]["combined"]["top_strategy"] == "BreakoutVB"
    assert iv["concentration"]["combined"]["top_strategy_share"] \
        == pytest.approx(30 / 34, abs=1e-3)


def test_broken_builder_is_isolated(_stub_metrics, monkeypatch):
    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(wd, "_bias_watchdog", boom)
    payload = wd.build_research_watchdogs_payload()
    by_id = _by_id(payload)
    assert by_id["top_trader_bias"]["error"] == "db down"
    # flush watchdog still healthy
    assert by_id["liquidation_flush"]["current"] == 12.3


def test_creeping_age_payload(_stub_metrics):
    """The creep watchdog reports the live creeping feeds + the episode state."""
    by_id = _by_id(wd.build_research_watchdogs_payload())
    creep_wd = by_id["feed_age_creep"]
    assert creep_wd["current"] == 1
    assert creep_wd["target"] == 0
    assert creep_wd["progress_pct"] == 0.0
    assert creep_wd["min_days"] == 5
    assert creep_wd["triggered"] is True
    assert creep_wd["samples"] == 1  # alert episodes so far
    assert creep_wd["last_run"]["verdict"] == "CREEP DETECTED"
    feeds = creep_wd["feeds"]
    assert len(feeds) == 1
    assert feeds[0]["feed"] == "liquidation_okx"
    assert feeds[0]["days"] == 5
    assert feeds[0]["growth_frac"] == pytest.approx(0.417)
    assert feeds[0]["last_max_age_sec"] == 2100.0
    assert creep_wd["report_path"] == "docs/archive/FEED_AGE_CREEP_RECHECK_RESULT.md"


def test_creeping_age_quiet_when_nothing_detected(_stub_metrics, monkeypatch):
    monkeypatch.setattr(wd, "detect_creeping_age", lambda contracts: {})
    by_id = _by_id(wd.build_research_watchdogs_payload())
    creep_wd = by_id["feed_age_creep"]
    assert creep_wd["current"] == 0
    assert creep_wd["feeds"] == []
    # episode state persists even while quiet (triggered stays sticky)
    assert creep_wd["triggered"] is True


def test_cadence_watchdog_payload(_stub_metrics):
    """The cadence watchdog reports feeds DEGRADING now (recent median > own
    historical p99) + the episode state."""
    by_id = _by_id(wd.build_research_watchdogs_payload())
    cad = by_id["feed_cadence"]
    assert cad["current"] == 1
    assert cad["target"] == 0
    assert cad["progress_pct"] == 0.0
    assert cad["triggered"] is True
    assert cad["samples"] == 1  # alert episodes so far
    assert cad["last_run"]["verdict"] == "DEGRADING"
    feeds = cad["feeds"]
    assert len(feeds) == 1
    assert feeds[0]["feed"] == "liquidation_okx"
    assert feeds[0]["recent_median_sec"] == 600.0
    assert feeds[0]["hist_p99_sec"] == 45.0
    assert feeds[0]["trend_sec_per_gap"] == 8.0


def test_cadence_watchdog_ok_when_nothing_degrading(_stub_metrics, monkeypatch, tmp_path):
    write_cadence_artifact(monkeypatch, tmp_path, {
        "now_ms": 1,
        "feeds": {"liquidation_okx": {"status": "OK", "events": 999}},
    })
    by_id = _by_id(wd.build_research_watchdogs_payload())
    cad = by_id["feed_cadence"]
    assert cad["current"] == 0
    assert cad["feeds"] == []
    # episode state persists even while quiet (triggered stays sticky)
    assert cad["triggered"] is True


def test_cadence_watchdog_never_scans_live(_stub_metrics, monkeypatch):
    """Regression 2026-12-23: the scan costs ~5s of per-feed timestamp reads
    at current DB size — run inside an HTTP request it blocked the research
    bundle past the dashboard_proxy connect timeout and produced the 502s
    that pinned the LF panels in Waiting. The panel must render the
    supervisor's artifact and never invoke the scanner."""
    import scripts.research.feed_cadence_diagnostic as diag

    def _boom(*a, **k):
        raise AssertionError("run_cadence_diagnostic called from the panel")

    monkeypatch.setattr(diag, "run_cadence_diagnostic", _boom)
    by_id = _by_id(wd.build_research_watchdogs_payload())
    cad = by_id["feed_cadence"]
    assert cad["available"] is True
    assert cad["current"] == 1
    assert cad["artifact_ms"] == 1_752_000_000_000
    assert cad["artifact_age_s"] is not None and cad["artifact_age_s"] > 0


def test_cadence_watchdog_missing_artifact_degrades_without_scan(
        _stub_metrics, monkeypatch, tmp_path):
    import scripts.research.feed_cadence_diagnostic as diag

    monkeypatch.setattr(diag, "LATEST_PATH", tmp_path / "does-not-exist.json")

    def _boom(*a, **k):
        raise AssertionError("run_cadence_diagnostic called from the panel")

    monkeypatch.setattr(diag, "run_cadence_diagnostic", _boom)
    by_id = _by_id(wd.build_research_watchdogs_payload())
    cad = by_id["feed_cadence"]
    assert cad["available"] is False
    assert cad["current"] is None
    assert cad["feeds"] == []
    assert "supervisor" in cad["reason"]
    # episode state still renders — a missing artifact must not blank the row
    assert cad["triggered"] is True


def test_cadence_watchdog_corrupt_artifact_degrades(_stub_metrics, monkeypatch, tmp_path):
    import scripts.research.feed_cadence_diagnostic as diag

    bad = tmp_path / "feed_cadence_latest.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(diag, "LATEST_PATH", bad)
    by_id = _by_id(wd.build_research_watchdogs_payload())
    cad = by_id["feed_cadence"]
    assert cad["available"] is False
    assert "artefacto" in cad["reason"]


class TestResearchWatchdogsEndpoint:
    """The /api/research_watchdogs REST endpoint serves both watchdogs."""

    pytestmark = pytest.mark.integration_offline

    def setup_method(self):
        import src.dashboard.web as web

        self._web = web
        self._orig_engine = web._engine
        web._engine = None
        self.app, self.sio, _ = web.create_app({"mode": "paper"})
        self.client = self.app.test_client()

    def teardown_method(self):
        self._web._engine = self._orig_engine

    def test_endpoint_returns_all_watchdog_ids(self):
        r = self.client.get("/api/research_watchdogs")
        assert r.status_code == 200
        ids = {w.get("id") for w in r.get_json()["watchdogs"]}
        assert ids == {
            "top_trader_bias", "liquidation_flush", "iv_gate_shadow",
            "feed_age_creep", "feed_cadence", "overnight_session",
        }


class TestResearchWatchdogsTemplate:
    """The panel markup renders the projected IV decision."""

    pytestmark = pytest.mark.unit

    def test_panel_renders_projected_iv_decision(self) -> None:
        html = (ROOT / "src" / "dashboard" / "templates" / "index.html").read_text(
            encoding="utf-8"
        )
        assert "w.id === \"iv_gate_shadow\"" in html
        assert "w.projected" in html
        assert "pr.status === \"PROMOTE\"" in html
        assert "→ " in html and "(proj)" in html
        assert "high_net_usd" in html
        assert "low_net_usd" in html

    def test_panel_renders_feed_age_creep(self) -> None:
        html = (ROOT / "src" / "dashboard" / "templates" / "index.html").read_text(
            encoding="utf-8"
        )
        # the creep watchdog renders the creeping feed names in red
        assert "w.id === \"feed_age_creep\"" in html
        assert "CREEP ATIVO" in html
        assert "w.feeds" in html
        assert "growth_frac" in html
        assert "sem creep — ok" in html

    def test_panel_renders_feed_cadence_degrading(self) -> None:
        html = (ROOT / "src" / "dashboard" / "templates" / "index.html").read_text(
            encoding="utf-8"
        )
        # the cadence watchdog renders DEGRADING feeds in red with the
        # recent-median-vs-historical-p99 comparison
        assert "w.id === \"feed_cadence\"" in html
        assert "DEGRADING (" in html
        assert "cadência ok" in html
        assert "recent_median_sec" in html
        assert "hist_p99_sec" in html
        assert "med " in html and " > p99 " in html

    def test_panel_renders_overnight_session(self) -> None:
        html = (ROOT / "src" / "dashboard" / "templates" / "index.html").read_text(
            encoding="utf-8"
        )
        # the overnight watchdog renders the queue state + last session
        assert "w.id === \"overnight_session\"" in html
        assert "w.next_ready" in html
        assert "k_floor_ok" in html
        assert "nada READY" in html
        assert "w.last_session" in html
        # the unit label for the sessions progress bar
        assert "sessões" in html

    def test_panel_marks_concentration_caveat_yellow(self) -> None:
        html = (ROOT / "src" / "dashboard" / "templates" / "index.html").read_text(
            encoding="utf-8"
        )
        # the projected verdict turns amber + a ⚠ conc tag when one strategy /
        # symbol drives ~80%+ of the sample
        assert "pr.concentration_caveat" in html
        assert "⚠ conc" in html
        assert "var(--warn, #d29922)" in html
