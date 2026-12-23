"""Dashboard payload for the research watchdog auto-rerun gates.

One supervisor process runs both evidence gates (bias screening + liquidation
flush) and writes a SINGLE shared state file
(``scripts/research/research_watchdog_supervisor.py`` ->
``data/research/research_watchdogs_state.json``). This module reads the live
DBs + that shared state and shapes them into a small read-only payload for
the dashboard. It imports the supervisors'/scripts' pure metric helpers so
the thresholds and queries stay single-source-of-truth.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List

from scripts.research.iv_gate_shadow_recheck import (
    TARGET_CLOSED as IV_TARGET_CLOSED,
    concentration_caveat as iv_concentration_caveat,
    project_decision,
    run_comparison as run_iv_comparison,
)
from scripts.research.feed_age_creep_recheck import (  # noqa: E402
    CREEP_MIN_DAYS,
    detect_creeping_age,
    resolve_contracts as resolve_creep_contracts,
)
from scripts.research.liquidation_flush_recheck import (
    TARGET_DAYS as FLUSH_TARGET_DAYS,
)
from scripts.research.overnight_nightly import build_nightly_status  # noqa: E402
from scripts.research.liquidation_flush_recheck import real_span_days
from scripts.research.research_watchdog_supervisor import load_shared_state
from scripts.research.top_trader_bias_recheck import (
    TARGET_DATES as BIAS_TARGET_DATES,
)
from scripts.research.top_trader_bias_recheck import bias_date_count


def _progress_pct(current: float, target: int) -> float:
    if target <= 0:
        return 0.0
    return round(min(100.0, 100.0 * current / target), 1)


def _bias_watchdog() -> Dict[str, Any]:
    n_dates, n_samples, _mn, _mx = bias_date_count()
    state = load_shared_state()["top_trader_bias"]
    runs = state.get("runs") or []
    return {
        "id": "top_trader_bias",
        "label": "Top-trader bias screening",
        "script": "scripts/research/research_watchdog_supervisor.py",
        "metric_label": "datas de bias cobertas",
        "unit": "datas",
        "current": n_dates,
        "target": BIAS_TARGET_DATES,
        "progress_pct": _progress_pct(n_dates, BIAS_TARGET_DATES),
        "samples": n_samples,
        "triggered": bool(state.get("triggered")),
        "last_run": runs[-1] if runs else None,
        "report_path": "docs/archive/TOP_TRADER_BIAS_RECHECK_RESULT.md",
        "probe_report_path": "docs/archive/FEATURE_SCREENING_TOP_TRADER_BIAS.md",
    }


def _flush_watchdog() -> Dict[str, Any]:
    span_days, n_events = real_span_days()
    state = load_shared_state()["liquidation_flush"]
    runs = state.get("runs") or []
    return {
        "id": "liquidation_flush",
        "label": "Liquidation flush recheck",
        "script": "scripts/research/research_watchdog_supervisor.py",
        "metric_label": "dias do feed real (okx/bybit)",
        "unit": "dias",
        "current": round(span_days, 2),
        "target": FLUSH_TARGET_DAYS,
        "progress_pct": _progress_pct(span_days, FLUSH_TARGET_DAYS),
        "samples": n_events,
        "triggered": bool(state.get("triggered")),
        "last_run": runs[-1] if runs else None,
        "report_path": "docs/archive/LIQUIDATION_FLUSH_RECHECK_RESULT.md",
    }


def _iv_gate_watchdog() -> Dict[str, Any]:
    """IV gate watchdog with the projected decision from the CURRENT slices.

    One ``run_iv_comparison()`` call feeds both the progress counters and the
    projection (PROMOTE/REJECT before the n>=30 trigger fires). A broken DB
    degrades to zero counters + an N/A projection — never an error.
    """
    state = load_shared_state()["iv_gate_shadow"]
    runs = state.get("runs") or []
    report = run_iv_comparison()
    if report is None or report.get("error"):
        n_closed = n_high = n_low = 0
        projected = {
            "status": "N/A",
            "provisional": True,
            "n_closed": 0,
            "high_net_usd": None,
            "low_net_usd": None,
            "detail": "sem relatório de comparação (DB em falta?).",
        }
        concentration = {
            "flagged": False,
            "threshold": 0.8,
            "combined": {},
            "by_class": {},
        }
    else:
        hi = report["slices"]["high_iv"]
        lo = report["slices"]["low_iv"]
        n_high = hi["n_closed"] or 0
        n_low = lo["n_closed"] or 0
        n_closed = n_high + n_low
        concentration = iv_concentration_caveat(report)
        projected = project_decision(hi, lo, concentration=concentration)
    return {
        "id": "iv_gate_shadow",
        "label": "IV gate shadow recheck",
        "script": "scripts/research/research_watchdog_supervisor.py",
        "metric_label": "closed trades com decisão IV",
        "unit": "trades",
        "current": n_closed,
        "target": IV_TARGET_CLOSED,
        "progress_pct": _progress_pct(n_closed, IV_TARGET_CLOSED),
        "samples": n_high + n_low,
        "projected": projected,
        "concentration": concentration,
        "triggered": bool(state.get("triggered")),
        "last_run": runs[-1] if runs else None,
        "report_path": "docs/archive/IV_GATE_SHADOW_RECHECK_RESULT.md",
    }


def _creeping_age_watchdog() -> Dict[str, Any]:
    """Feed age creep — feeds with consistent daily max-age growth.

    Reads the live detection (research DB rollup + deployment contracts) and
    the supervisor's shared state (episodes alerted so far). ``current`` is
    the number of feeds creeping RIGHT NOW; ``feeds`` carries the detail for
    the panel; ``target`` is 0 so the progress bar stays neutral.
    """
    detected = detect_creeping_age(resolve_creep_contracts())
    state = load_shared_state()["feed_age_creep"]
    runs = state.get("runs") or []
    feeds = [
        {
            "feed": f,
            "days": d["days"],
            "first_max_age_sec": d["first_max_age_sec"],
            "last_max_age_sec": d["last_max_age_sec"],
            "growth_sec": d["growth_sec"],
            "growth_frac": d["growth_frac"],
            "last_day_start_ms": d["last_day_start_ms"],
        }
        for f, d in sorted(detected.items())
        if d.get("creeping")
    ]
    return {
        "id": "feed_age_creep",
        "label": "Feed age creep (max diário a subir)",
        "script": "scripts/research/research_watchdog_supervisor.py",
        "metric_label": "feeds com max age diário em crescimento",
        "unit": "feeds",
        "current": len(feeds),
        "target": 0,
        "progress_pct": 0.0,
        "min_days": CREEP_MIN_DAYS,
        "samples": len(runs),
        "feeds": feeds,
        "triggered": bool(state.get("triggered")),
        "last_run": runs[-1] if runs else None,
        "report_path": "docs/archive/FEED_AGE_CREEP_RECHECK_RESULT.md",
    }


def _cadence_watchdog() -> Dict[str, Any]:
    """Feed cadence — contracted feeds whose recent cadence is consistently
    slower than their own historical p99 (DEGRADING).

    Reads the supervisor's latest persisted report
    (``data/research/feed_cadence_latest.json``, written by
    ``write_cadence_report`` after every scan) — the panel and the alert
    render the SAME computation, so they cannot disagree. The scan itself
    (~5 s of per-feed timestamp reads at current DB size) must never run
    inside a dashboard HTTP request: it blocked the research bundle past the
    dashboard_proxy connect timeout and produced the intermittent 502s that
    pinned the LF panels in "Waiting..." (incident 2026-12-23). A missing or
    unreadable artifact degrades the fragment — it never triggers a scan.
    """
    state = load_shared_state()["feed_cadence"]
    runs = state.get("runs") or []
    base: Dict[str, Any] = {
        "id": "feed_cadence",
        "label": "Feed cadence (gaps vs p95/p99)",
        "script": "scripts/research/research_watchdog_supervisor.py",
        "metric_label": "feeds DEGRADING (mediana recente > p99 histórico)",
        "unit": "feeds",
        "target": 0,
        "progress_pct": 0.0,
        "samples": len(runs),
        "triggered": bool(state.get("triggered")),
        "last_run": runs[-1] if runs else None,
        "report_path": "",
    }
    try:
        # Deferred import: loading feed_cadence_diagnostic at module level
        # charged every bot process with its heavy import chain for a panel
        # fragment. Importing here does not scan anything — only calling
        # run_cadence_diagnostic does, and this fragment never does.
        from scripts.research.feed_cadence_diagnostic import LATEST_PATH  # noqa: E402
        import json  # noqa: E402
        raw = LATEST_PATH.read_text(encoding="utf-8")
        report = json.loads(raw)
    except FileNotFoundError:
        return {**base, "current": None, "feeds": [], "available": False,
                "reason": "supervisor ainda não persistiu o relatório de cadência"}
    except Exception as exc:  # noqa: BLE001 — degrade, never scan
        return {**base, "current": None, "feeds": [], "available": False,
                "reason": f"artefacto ilegível: {str(exc)[:120]}"}
    feeds = [
        {
            "feed": f,
            "status": d["status"],
            "hist_p95_sec": d.get("hist_p95_sec"),
            "hist_p99_sec": d.get("hist_p99_sec"),
            "recent_median_sec": d.get("recent_median_sec"),
            "recent_p95_sec": d.get("recent_p95_sec"),
            "latest_gap_sec": d.get("latest_gap_sec"),
            "trend_sec_per_gap": d.get("trend_sec_per_gap"),
        }
        for f, d in sorted((report.get("feeds") or {}).items())
        if d.get("status") == "DEGRADING"
    ]
    artifact_ms = report.get("now_ms")
    age_s = (time.time() * 1000 - artifact_ms) / 1000.0 if artifact_ms else None
    return {
        **base,
        "current": len(feeds),
        "feeds": feeds,
        "available": True,
        "artifact_ms": artifact_ms,
        "artifact_age_s": round(age_s, 1) if age_s is not None else None,
    }


def _overnight_watchdog() -> Dict[str, Any]:
    """Overnight research sessions — the nightly runner's queue + verdicts.

    Reads the wrapper's status file (NIGHTLY_STATUS.json): what is READY next,
    whether the last session completed, and the recent verdict history. Never
    runs the runner — a dashboard poll must stay cheap.
    """
    status = build_nightly_status()
    last = status.get("last_session") or {}
    ready = status.get("next_ready")
    recent = status.get("recent_sessions") or []
    return {
        "id": "overnight_session",
        "label": "Overnight research (nightly runner)",
        "script": "scripts/research/overnight_nightly.py",
        "metric_label": "sessões recentes com veredicto",
        "unit": "sessions",
        "current": len(recent),
        "target": 5,
        "progress_pct": _progress_pct(len(recent), 5),
        "next_ready": ready,
        "last_session": last,
        "recent_sessions": recent[:5],
        "reason": status.get("reason", ""),
        "triggered": bool(last and last.get("returncode") == 0
                          and any(v == "KEEP" for v in last.get("verdicts", []))),
        "last_run": last or None,
        "report_path": str(status.get("ledger_path", "")),
    }


def build_research_watchdogs_payload() -> Dict[str, Any]:
    """Assemble the read-only watchdog status (bias + flush + iv + creep +
    cadence + overnight sessions)."""
    watchdogs: List[Dict[str, Any]] = []
    builders = [
        ("top_trader_bias", _bias_watchdog),
        ("liquidation_flush", _flush_watchdog),
        ("iv_gate_shadow", _iv_gate_watchdog),
        ("feed_age_creep", _creeping_age_watchdog),
        ("feed_cadence", _cadence_watchdog),
        ("overnight_session", _overnight_watchdog),
    ]
    for wd_id, builder in builders:
        try:
            watchdogs.append(builder())
        except Exception as exc:  # noqa: BLE001
            # A watchdog with a broken DB/state must not take the panel down.
            watchdogs.append({"id": wd_id, "error": str(exc)})
    return {
        "generated_ms": int(time.time() * 1000),
        "watchdogs": watchdogs,
    }
