#!/usr/bin/env python3
"""Research watchdog supervisor — one process, one shared state, three gates.

Unifies the three auto-rerun evidence gates that previously ran as separate
``nohup`` processes:

  * **Top-trader bias screening** re-runs
    ``scripts/research/feature_screening_top_trader_bias.py --json-out`` once
    ``top_trader_bias_samples`` covers ≥20 distinct UTC dates (the strict
    bootstrap gate is structurally unreachable below that).
  * **Liquidation flush recheck** re-runs ``scripts/research/liquidation_flush_shadow.py``
    once the real okx/bybit feed spans ≥30 days.
  * **IV gate shadow recheck** re-runs the high_iv vs low_iv comparison
    (``scripts/research/iv_gate_shadow_recheck.py``) once ≥30 closed executed trades
    carry an IV decision, and decides shadow vs enforcement (threshold 66.7).
  * **Feed age creep** (``scripts/research/feed_age_creep_recheck.py``) monitors the
    daily max-age rollup and alerts when any contracted feed shows a
    consistent staircase (non-decreasing daily max over ≥5 days, growing a
    meaningful fraction of its silence threshold) — fire-once per episode,
    re-armed when the feed recovers.
  * **Feed cadence** (``scripts/research/feed_cadence_diagnostic.py``) compares each
    contracted feed's recent inter-event gaps against its own historical
    p95/p99 and alerts when a feed turns **DEGRADING** (recent median above
    its historical p99 — consistently slower than it used to be) —
    fire-once per episode, re-armed on recovery.
  * **Bot alive** monitors ``data/live/bot.lock`` + ``logs/bot.log`` and
    alerts when the trading process died (stale lock PID) or froze (PID
    alive but log silent > 15min) — the 2026-09-16 incident had the bot
    down ~16h before anyone noticed because no watchdog watched the
    process itself. Alert once per episode, re-armed on recovery.

All eight are **read-only evidence gates**: they run probes and write decision
reports; nothing here trades or touches the OMS.

State is held in ONE gitignored file (``data/research/research_watchdogs_state.json``)
with a per-watchdog subtree, so a restart never re-triggers a completed run
and the dashboard reads a single source of truth. On first run the supervisor
migrates the legacy per-watchdog state files
(``top_trader_bias_recheck_state.json`` / ``liquidation_flush_recheck_state.json``)
so an already-consumed trigger is not re-fired.

The probe/verdict/report helpers are imported from the two original scripts
(no duplication): ``scripts/research/top_trader_bias_recheck.py`` and
``scripts/research/liquidation_flush_recheck.py`` remain the metric + report home.

Usage:
  python scripts/research/research_watchdog_supervisor.py            # daemon (every 6h)
  python scripts/research/research_watchdog_supervisor.py --once     # single check, exit
  python scripts/research/research_watchdog_supervisor.py --force    # run probes now
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

STATE_DIR = ROOT / "data" / "research"
STATE_PATH = STATE_DIR / "research_watchdogs_state.json"
RUN_LOCK_PATH = STATE_DIR / ".watchdog_supervisor.lock"

CHECK_HOURS = 6.0

WATCHDOG_IDS = (
    "top_trader_bias",
    "liquidation_flush",
    "iv_gate_shadow",
    "feed_age_creep",
    "feed_cadence",
    "liq_feed_gap",
    "nightly_keepalive",
    "overnight_stale",
    "bot_alive",
)

# ── helpers reused from the per-gate scripts (single source of truth) ──
from scripts.research.top_trader_bias_recheck import (  # noqa: E402
    TARGET_DATES as BIAS_TARGET_DATES,
    best_candidate,
    bias_date_count,
    load_result,
    run_probe as run_bias_probe,
    verdict as bias_verdict,
    write_report as write_bias_report,
)
from scripts.research.liquidation_flush_recheck import (  # noqa: E402
    DB_PATH as LIQ_DB_PATH,
    REAL_SOURCES as LIQ_REAL_SOURCES,
    TARGET_DAYS as FLUSH_TARGET_DAYS,
    extract_cell,
    real_span_days,
    run_simulation as run_flush_simulation,
    verdict as flush_verdict,
    write_report as write_flush_report,
)
from scripts.research.iv_gate_shadow_recheck import (  # noqa: E402
    IV_THRESHOLD,
    REPORT_PATH as IV_REPORT_PATH,
    TARGET_CLOSED as IV_TARGET_CLOSED,
    iv_decision_count,
    run_comparison as run_iv_comparison,
    verdict as iv_verdict,
    write_report as write_iv_report,
)
from scripts.research.feed_age_creep_recheck import (  # noqa: E402
    CREEP_MIN_DAYS,
    detect_creeping_age,
    resolve_contracts,
    write_report as write_creep_report,
)
from scripts.research.feed_cadence_diagnostic import (  # noqa: E402
    DEFAULT_DB as CADENCE_DEFAULT_DB,
    run_cadence_diagnostic,
    write_cadence_report,
)
from src.core.engine import feed_silence_contracts  # noqa: E402
from src.utils.config import load_config  # noqa: E402
from src.utils.instance_lock import _pid_alive  # noqa: E402

# Legacy per-watchdog state files (migration source on first run).
LEGACY_STATE_PATHS: Dict[str, Path] = {
    "top_trader_bias": STATE_DIR / "top_trader_bias_recheck_state.json",
    "liquidation_flush": STATE_DIR / "liquidation_flush_recheck_state.json",
}


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] {msg}", flush=True)


def build_alert_notifier() -> Optional[Any]:
    """Build the AlertNotifier from config + env (same resolution as main.py).

    Returns None when alerts are disabled or unconfigured — the watchdog then
    only logs the PROMOTE decision (never blocks the gate on a missing
    notifier).
    """
    try:
        from src.alerts.notifier import AlertConfig, AlertNotifier
        from src.utils.config import load_config

        cfg = load_config()
        token = (cfg.get("alerts.telegram_bot_token") or "").strip()
        if not token:
            token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
        chat_ids: list = []
        raw_chat = (cfg.get("alerts.telegram_chat_id") or "").strip()
        if not raw_chat:
            raw_chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
        if raw_chat:
            chat_ids.append(raw_chat)
        extra = (os.environ.get("TELEGRAM_CHAT_IDS") or "").strip()
        if extra:
            chat_ids.extend(c.strip() for c in extra.split(",") if c.strip())
        alert_cfg = AlertConfig(
            enabled=bool(cfg.get("alerts.enabled", False)),
            telegram_bot_token=token or None,
            telegram_chat_id=chat_ids[0] if chat_ids else None,
            discord_webhook_url=cfg.get("alerts.discord_webhook_url"),
            min_level=cfg.get("alerts.min_level", "info"),
        )
        notifier = AlertNotifier(alert_cfg)
        if not alert_cfg.enabled:
            log("alerts disabled (alerts.enabled=false) — PROMOTE será só logado")
        return notifier
    except Exception as exc:  # noqa: BLE001
        log(f"alert notifier unavailable: {exc}")
        return None


def notify_iv_verdict(report: Dict[str, Any], v: Dict[str, Any]) -> None:
    """Fire the IV gate verdict alert best-effort — never blocks the gate.

    Fires for **both** PROMOTE and REJECT (each is a decision at the
    evidence gate the operator should see — promote means flip the router,
    reject means the live sample contradicts the backtest and shadow stays).
    Builds the notifier per call (cheap, and the supervisor may run outside
    the bot process), sends with a timeout, and swallows every failure so the
    watchdog's own decision/state flow is unaffected.
    """
    notifier = build_alert_notifier()
    if notifier is None:
        log(f"iv: {v['verdict']} alert skipped — no notifier")
        return
    try:
        asyncio.run(
            asyncio.wait_for(
                notifier.iv_gate_verdict(report=report, verdict=v),
                timeout=15,
            )
        )
        log(f"iv: {v['verdict']} alert sent")
    except Exception as exc:  # noqa: BLE001
        log(f"iv: {v['verdict']} alert failed (best-effort): {exc}")


def fresh_state() -> Dict[str, Dict[str, Any]]:
    """Empty shared state: one (triggered, runs) subtree per watchdog.

    ``feed_age_creep`` additionally keeps ``feeds_alerted`` — feed -> day
    when the current alert episode started. A feed stays in the map while
    it keeps creeping (no re-alert), and is dropped when it recovers so a
    new episode re-arms.
    """
    return {
        "top_trader_bias": {"triggered": False, "runs": []},
        "liquidation_flush": {"triggered": False, "runs": []},
        "iv_gate_shadow": {"triggered": False, "runs": []},
        "feed_age_creep": {
            "triggered": False,
            "runs": [],
            "feeds_alerted": {},
        },
        "feed_cadence": {
            "triggered": False,
            "runs": [],
            "feeds_alerted": {},
        },
        "liq_feed_gap": {
            "triggered": False,
            "runs": [],
            "open_gap_start_ms": None,
        },
        "nightly_keepalive": {
            "triggered": False,
            "runs": [],
            "alerted_since_ms": None,
        },
        "overnight_stale": {
            "triggered": False,
            "runs": [],
            "alerted_since_ms": None,
            "fail_alerted_since_ms": None,
        },
        "bot_alive": {
            "triggered": False,
            "runs": [],
            "alerted_since_ms": None,
        },
    }


def _normalize_sub(raw: Any) -> Dict[str, Any]:
    sub = raw if isinstance(raw, dict) else {}
    out: Dict[str, Any] = {
        "triggered": bool(sub.get("triggered", False)),
        "runs": list(sub.get("runs") or []),
    }
    if sub.get("feeds_alerted") is not None:
        out["feeds_alerted"] = dict(sub.get("feeds_alerted") or {})
    if "open_gap_start_ms" in sub:
        out["open_gap_start_ms"] = sub.get("open_gap_start_ms")
    if "alerted_since_ms" in sub:
        out["alerted_since_ms"] = sub.get("alerted_since_ms")
    if "fail_alerted_since_ms" in sub:
        out["fail_alerted_since_ms"] = sub.get("fail_alerted_since_ms")
    return out


def load_shared_state(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Load the shared state; migrate legacy per-watchdog files if needed.

    The shared file is canonical. When it is missing, adopt the legacy files'
    ``triggered`` / ``runs`` (so a completed gate is never re-fired after the
    upgrade) and persist the merged result.
    """
    state_path = path or STATE_PATH
    if state_path.exists():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            state = fresh_state()
            for key in WATCHDOG_IDS:
                state[key] = _normalize_sub(raw.get(key))
            return state
        except Exception:
            log("shared state corrupt — rebuilding from legacy files")

    state = fresh_state()
    migrated = False
    # An explicit state path scopes legacy lookup to the same directory —
    # without this, tests/temp runs silently adopt the real production
    # legacy files and can never observe a fresh state.
    legacy_map = LEGACY_STATE_PATHS if path is None else {
        k: state_path.parent / p.name for k, p in LEGACY_STATE_PATHS.items()
    }
    for key, legacy in legacy_map.items():
        if legacy.exists():
            try:
                old = json.loads(legacy.read_text(encoding="utf-8"))
                state[key] = _normalize_sub(old)
                migrated = True
                log(f"migrated '{key}' state from {legacy.name}")
            except Exception:
                log(f"legacy state for '{key}' unreadable — starting fresh")
    if migrated:
        save_shared_state(state, path=state_path)
    return state


def _run_lock_acquired() -> bool:
    """Single-instance guard — cron ticks and manual runs must not overlap
    (two concurrent runs raced on the shared-state tmp file, 2026-09-29)."""
    try:
        if RUN_LOCK_PATH.exists():
            try:
                pid = int(RUN_LOCK_PATH.read_text(
                    encoding="utf-8").strip() or 0)
            except ValueError:
                pid = 0
            if pid and pid != os.getpid() and _pid_alive(pid):
                return False
        RUN_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        RUN_LOCK_PATH.write_text(str(os.getpid()), encoding="utf-8")
        return True
    except OSError:
        return False


def _run_lock_release() -> None:
    try:
        if (RUN_LOCK_PATH.exists()
                and RUN_LOCK_PATH.read_text(encoding="utf-8").strip()
                == str(os.getpid())):
            RUN_LOCK_PATH.unlink()
    except OSError:
        pass


def save_shared_state(
    state: Dict[str, Dict[str, Any]], path: Optional[Path] = None
) -> None:
    state_path = path or STATE_PATH
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_name(f"{state_path.stem}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(state_path)


# ── bias screening gate ──────────────────────────────────────────────

def check_bias(
    shared: Dict[str, Dict[str, Any]],
    *,
    force: bool = False,
) -> bool:
    """Re-run the bias screening probe when ≥20 dates and not yet triggered."""
    sub = shared["top_trader_bias"]
    if sub.get("triggered") and not force:
        n_dates, n_samples, _mn, _mx = bias_date_count()
        log(f"bias: watch-only — already triggered ({n_dates} datas, "
            f"{n_samples} amostras)")
        return False
    n_dates, n_samples, _mn, _mx = bias_date_count()
    log(f"bias: {n_dates}/{BIAS_TARGET_DATES} datas ({n_samples} amostras)")
    if not force and n_dates < BIAS_TARGET_DATES:
        log(f"bias: abaixo de {BIAS_TARGET_DATES} datas — a saltar "
            f"({n_dates / BIAS_TARGET_DATES * 100:.0f}%)")
        return False

    json_path = run_bias_probe()
    if json_path is None:
        log("bias: recheck abortado — probe sem JSON")
        return False
    data = load_result(json_path)
    cells = data.get("cells") or []
    meta = data.get("meta") or {}
    v = bias_verdict(cells, int(meta.get("n_dates") or n_dates))
    write_bias_report(cells, meta, n_dates=n_dates, n_samples=n_samples, v=v)

    best = best_candidate(cells)
    run = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "n_dates": int(meta.get("n_dates") or n_dates),
        "n_samples": n_samples,
        "verdict": v,
        "n_survived": sum(
            1 for c in cells if not c.get("is_control") and c.get("survives")
        ),
        "best_feature": best.get("feature") if best else None,
        "best_ic": round(float(best.get("ic") or 0.0), 4) if best else None,
        "json": str(json_path),
    }
    sub["runs"].append(run)
    if not force:
        sub["triggered"] = True
    save_shared_state(shared)
    log(f"bias: gate completo ({run['n_dates']} datas, "
        f"{run['n_survived']} survived) -> {v}")
    return True


# ── liquidation flush gate ───────────────────────────────────────────

def check_flush(
    shared: Dict[str, Dict[str, Any]],
    *,
    force: bool = False,
) -> bool:
    """Re-run the flush simulation when the real feed spans ≥30 days."""
    sub = shared["liquidation_flush"]
    if sub.get("triggered") and not force:
        span, n_events = real_span_days()
        log(f"flush: watch-only — already triggered ({span:.2f}d, "
            f"{n_events} eventos)")
        return False
    span, n_events = real_span_days()
    log(f"flush: feed real {span:.2f}/{FLUSH_TARGET_DAYS} dias "
        f"({n_events} eventos)")
    if not force and span < FLUSH_TARGET_DAYS:
        log(f"flush: abaixo de {FLUSH_TARGET_DAYS}d — a saltar "
            f"({span / FLUSH_TARGET_DAYS * 100:.0f}%)")
        return False

    sim_path = run_flush_simulation()
    if sim_path is None:
        log("flush: recheck abortado — simulação sem JSON")
        return False
    data = json.loads(sim_path.read_text(encoding="utf-8"))
    cell = extract_cell(data.get("results") or [], "real")
    if cell is None:
        log("flush: recheck abortado — célula REAL ETH p90/30m/fade não encontrada")
        return False

    write_flush_report(cell, span, n_events, sim_path)
    run = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "span_days": round(span, 2),
        "events": n_events,
        "sim_json": str(sim_path),
        "cell": cell,
        "verdict": flush_verdict(cell),
    }
    sub["runs"].append(run)
    if not force:
        sub["triggered"] = True
    save_shared_state(shared)
    log(f"flush: gate completo (n={cell['n']} PF={cell['profit_factor']} "
        f"avg={cell['avg_net_bps']:+.2f}bps) -> {run['verdict']}")
    return True


# ── IV gate shadow gate ───────────────────────────────────────────────

def check_iv_gate(
    shared: Dict[str, Dict[str, Any]],
    *,
    force: bool = False,
) -> bool:
    """Re-run the IV comparison when ≥30 closed trades carry an IV decision.

    Decides shadow vs enforcement (threshold 66.7) via the recheck verdict.
    """
    sub = shared["iv_gate_shadow"]
    if sub.get("triggered") and not force:
        n_closed, _h, _l = iv_decision_count()
        log(f"iv: watch-only — already triggered ({n_closed} closed com decisão IV)")
        return False
    n_closed, n_high, n_low = iv_decision_count()
    log(f"iv: {n_closed}/{IV_TARGET_CLOSED} closed com decisão IV "
        f"(high_iv={n_high}, low_iv={n_low})")
    if not force and n_closed < IV_TARGET_CLOSED:
        log(f"iv: abaixo de {IV_TARGET_CLOSED} closed — a saltar "
            f"({n_closed / IV_TARGET_CLOSED * 100:.0f}%)")
        return False

    report = run_iv_comparison()
    if report is None:
        log("iv: recheck abortado — sem relatório de comparação")
        return False
    v = iv_verdict(report)
    write_iv_report(report, v, n_closed, n_high, n_low)
    run = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "n_closed": n_closed,
        "n_high_closed": n_high,
        "n_low_closed": n_low,
        "verdict": v["status"],
        "detail": v["detail"],
        "threshold": IV_THRESHOLD,
        "report_path": str(IV_REPORT_PATH),
        "slices": report.get("slices", {}),
    }
    sub["runs"].append(run)
    if not force:
        sub["triggered"] = True
    save_shared_state(shared)
    # Human-in-the-loop: both decisions at the evidence gate reach the
    # operator — PROMOTE is the recommendation to flip the router from
    # shadow to enforcement, REJECT keeps shadow (the sample contradicts
    # the backtest). The alert carries the slice numbers either way.
    if v["status"] in ("PROMOTE", "REJECT"):
        notify_iv_verdict(report, run)
    log(f"iv: gate completo (n={n_closed}, high={n_high}, low={n_low}) -> {run['verdict']}")
    return True


# ── feed age creep watchdog ──────────────────────────────────────────

def notify_creeping_age(feed: str, d: Dict[str, Any], run: Dict[str, Any]) -> None:
    """Fire the creep alert best-effort — never blocks the detector.

    Same contract as ``notify_iv_verdict``: build the notifier per call,
    send with a timeout, swallow every failure.
    """
    notifier = build_alert_notifier()
    if notifier is None:
        log(f"creep: alert skipped for `{feed}` — no notifier")
        return
    msg = (
        f"⚠️ <b>FEED AGE CREEP</b>\n"
        f"`{feed}` max age diário a subir há {d['days']} dias consecutivos — "
        f"escada de {d['first_max_age_sec'] / 3600:.1f}h → "
        f"{d['last_max_age_sec'] / 3600:.1f}h "
        f"(+{d['growth_frac'] * 100:.0f}% do threshold)\n"
        f"A cadência está a degradar antes do silêncio — verificar o path "
        f"de entrega. Episódio: {run['ts']}"
    )
    try:
        asyncio.run(
            asyncio.wait_for(notifier.send(msg, "warning"), timeout=15)
        )
        log(f"creep: alert sent for `{feed}`")
    except Exception as exc:  # noqa: BLE001
        log(f"creep: alert failed for `{feed}` (best-effort): {exc}")


def check_creeping_age(
    shared: Dict[str, Dict[str, Any]],
    *,
    force: bool = False,
) -> bool:
    """Alert when any contracted feed shows consistent daily max-age growth.

    Edge-triggered per feed: a feed alerts once when it *starts* creeping
    (enters ``feeds_alerted``) and stays quiet while the episode continues;
    when it recovers (no longer flagged), it is dropped from
    ``feeds_alerted`` and a later re-creep alerts again. ``--force`` does not
    consume the episode state (it only forces a fresh detection + report).
    """
    sub = shared["feed_age_creep"]
    contracts = resolve_contracts()
    detected = detect_creeping_age(contracts)
    creeping = {f: d for f, d in detected.items() if d.get("creeping")}
    alerted = dict(sub.get("feeds_alerted") or {})
    fired = False
    for feed, d in sorted(creeping.items()):
        if feed in alerted:
            continue  # already alerting this episode
        alerted[feed] = d["last_day_start_ms"]
        run = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "feed": feed,
            "days": d["days"],
            "first_max_age_sec": d["first_max_age_sec"],
            "last_max_age_sec": d["last_max_age_sec"],
            "growth_sec": d["growth_sec"],
            "growth_frac": d["growth_frac"],
            "verdict": "CREEP DETECTED",
        }
        sub["runs"].append(run)
        sub["triggered"] = True
        fired = True
        notify_creeping_age(feed, d, run)
    # Recovery: a feed that stopped creeping leaves the alerted map, so the
    # next episode re-arms the alert.
    recovered = [f for f in alerted if f not in creeping]
    for feed in recovered:
        del alerted[feed]
    sub["feeds_alerted"] = alerted
    write_creep_report(detected, contracts)
    save_shared_state(shared)
    if recovered:
        log(f"creep: {len(recovered)} feed(s) recuperaram — episódio fechado "
            f"({', '.join(sorted(recovered))})")
    if creeping:
        log(f"creep: {len(creeping)} feed(s) em crescimento consistente "
            f"({', '.join(sorted(creeping))})")
    else:
        log("creep: sem feeds com max age diário em crescimento")
    return fired


# ── feed cadence watchdog ────────────────────────────────────────────

def cadence_diagnostic() -> Dict[str, Any]:
    """Live cadence verdict per contracted feed (OK/WATCH/DEGRADING...).

    Reuses ``run_cadence_diagnostic`` from the diagnostic script with THIS
    deployment's contracts and live DB — the single function the CLI, the
    dashboard and this watchdog all read, so the panel and the alert can
    never disagree on a feed's status.
    """
    contracts = feed_silence_contracts(load_config())
    return run_cadence_diagnostic(CADENCE_DEFAULT_DB, contracts)


def notify_cadence_degrading(feed: str, d: Dict[str, Any], run: Dict[str, Any]) -> None:
    """Fire the DEGRADING alert best-effort — never blocks the detector.

    Same contract as ``notify_creeping_age``: build the notifier per call,
    send with a timeout, swallow every failure.
    """
    notifier = build_alert_notifier()
    if notifier is None:
        log(f"cadence: alert skipped for `{feed}` — no notifier")
        return
    msg = (
        f"⚠️ <b>FEED CADENCE DEGRADING</b>\n"
        f"`{feed}` está consistentemente mais lento que o seu histórico: "
        f"mediana recente {d['recent_median_sec'] / 60:.1f}m vs p99 "
        f"histórico {d['hist_p99_sec'] / 60:.1f}m "
        f"(trend {d.get('trend_sec_per_gap', 0):+.2f}s/gap)\n"
        f"Entrega a degradar antes do silêncio — verificar o path. "
        f"Episódio: {run['ts']}"
    )
    try:
        asyncio.run(
            asyncio.wait_for(notifier.send(msg, "warning"), timeout=15)
        )
        log(f"cadence: alert sent for `{feed}`")
    except Exception as exc:  # noqa: BLE001
        log(f"cadence: alert failed for `{feed}` (best-effort): {exc}")


def check_cadence_degrading(
    shared: Dict[str, Dict[str, Any]],
    *,
    force: bool = False,
) -> bool:
    """Alert when any contracted feed turns DEGRADING (recent cadence
    consistently slower than its own historical p99).

    Edge-triggered per feed, exactly like ``check_creeping_age``: a feed
    alerts once when it *starts* DEGRADING (enters ``feeds_alerted``) and
    stays quiet while the episode continues; when the verdict recovers
    (OK/WATCH/insufficient/no_data), it is dropped and a later re-degrading
    alerts again. ``--force`` only forces a fresh diagnostic; it never
    consumes episode state.
    """
    sub = shared["feed_cadence"]
    report = cadence_diagnostic()
    # Accumulate the trend history + render the markdown report each check
    # (best-effort — a write failure never breaks the gate).
    write_cadence_report(report)
    degrading = {
        f: d for f, d in (report.get("feeds") or {}).items()
        if d.get("status") == "DEGRADING"
    }
    alerted = dict(sub.get("feeds_alerted") or {})
    fired = False
    for feed, d in sorted(degrading.items()):
        if feed in alerted:
            continue  # already alerting this episode
        alerted[feed] = int(report.get("now_ms") or time.time() * 1000)
        run = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "feed": feed,
            "status": "DEGRADING",
            "recent_median_sec": d.get("recent_median_sec"),
            "hist_p99_sec": d.get("hist_p99_sec"),
            "hist_p95_sec": d.get("hist_p95_sec"),
            "latest_gap_sec": d.get("latest_gap_sec"),
            "trend_sec_per_gap": d.get("trend_sec_per_gap"),
            "verdict": "DEGRADING",
        }
        sub["runs"].append(run)
        sub["triggered"] = True
        fired = True
        notify_cadence_degrading(feed, d, run)
    recovered = [f for f in alerted if f not in degrading]
    for feed in recovered:
        del alerted[feed]
    sub["feeds_alerted"] = alerted
    save_shared_state(shared)
    if recovered:
        log(f"cadence: {len(recovered)} feed(s) recuperaram — episódio fechado "
            f"({', '.join(sorted(recovered))})")
    if degrading:
        log(f"cadence: {len(degrading)} feed(s) DEGRADING "
            f"({', '.join(sorted(degrading))})")
    else:
        log("cadence: todos os feeds contratados mantêm a cadência histórica")
    return fired


# ── liquidation feed gap watchdog ─────────────────────────────────────
#
# The persisted `liquidation_events` series (okx+bybit) feeds the flush
# recheck. A silent gap once killed nine days of coverage (08-19..08-28)
# unnoticed. This watch fires once per gap *episode*: alert when the
# trailing silence exceeds the threshold, stay quiet while the gap stays
# open, re-arm when the feed resumes.

LIQ_GAP_ALERT_MS = 48 * 3_600_000      # 48h silence = gap (liq events are bursty)
LIQ_GAP_LOOKBACK_MS = 30 * 86_400_000  # worst inter-event gap over last 30d


def liq_gap_status() -> Dict[str, Any]:
    """Trailing silence + worst inter-event gap in the lookback window."""
    now_ms = int(time.time() * 1000)
    out: Dict[str, Any] = {
        "n_events": 0, "last_event_ms": None,
        "trailing_silence_ms": None, "worst_gap_ms": None,
        "worst_gap_start_ms": None,
    }
    if not LIQ_DB_PATH.exists():
        return out
    try:
        conn = sqlite3.connect(f"file:{LIQ_DB_PATH}?mode=ro", uri=True)
        cur = conn.cursor()
        ph = ",".join("?" * len(LIQ_REAL_SOURCES))
        cur.execute(
            f"SELECT timestamp_ms FROM liquidation_events "
            f"WHERE source IN ({ph}) AND timestamp_ms >= ? "
            f"ORDER BY timestamp_ms",
            (*LIQ_REAL_SOURCES, now_ms - LIQ_GAP_LOOKBACK_MS),
        )
        ts = [r[0] for r in cur.fetchall()]
        conn.close()
    except Exception as exc:
        log(f"liq_gap: DB read failed: {exc}")
        return out
    if not ts:
        return out
    out["n_events"] = len(ts)
    out["last_event_ms"] = ts[-1]
    out["trailing_silence_ms"] = now_ms - ts[-1]
    prev, worst, wstart = ts[0], 0, None
    for t in ts[1:]:
        if t - prev > worst:
            worst, wstart = t - prev, prev
        prev = t
    out["worst_gap_ms"] = worst
    out["worst_gap_start_ms"] = wstart
    return out


def notify_liq_gap(status: Dict[str, Any]) -> None:
    notifier = build_alert_notifier()
    if notifier is None:
        log("liq_gap: alert skipped — no notifier")
        return
    sil_h = (status.get("trailing_silence_ms") or 0) / 3_600_000
    worst_h = (status.get("worst_gap_ms") or 0) / 3_600_000
    msg = (
        f"⚠️ <b>LIQ FEED GAP</b>\n"
        f"`liquidation_events` (okx+bybit) silencioso há <b>{sil_h:.1f}h</b> "
        f"(limiar {LIQ_GAP_ALERT_MS // 3_600_000}h).\n"
        f"Pior gap nos últimos 30d: {worst_h:.1f}h.\n"
        f"Isto mata o flush recheck — verificar liquidation aggregator / bot up."
    )
    try:
        asyncio.run(asyncio.wait_for(notifier.send(msg, "warning"), timeout=15))
        log("liq_gap: alert sent")
    except Exception as exc:  # noqa: BLE001
        log(f"liq_gap: notify failed (best-effort): {exc}")


def check_liq_gap(
    shared: Dict[str, Dict[str, Any]],
    *,
    force: bool = False,
) -> bool:
    """Alert once per liquidation-feed silence episode."""
    sub = shared["liq_feed_gap"]
    status = liq_gap_status()
    sil = status.get("trailing_silence_ms")
    open_start = sub.get("open_gap_start_ms")

    if sil is not None and sil > LIQ_GAP_ALERT_MS:
        if open_start is None or force:
            sub["open_gap_start_ms"] = status["last_event_ms"]
            run = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "trailing_silence_h": round(sil / 3_600_000, 1),
                "worst_gap_30d_h": round((status.get("worst_gap_ms") or 0) / 3_600_000, 1),
                "n_events_30d": status["n_events"],
            }
            sub["runs"].append(run)
            save_shared_state(shared)
            notify_liq_gap(status)
            log(f"liq_gap: ALERT — feed silencioso há {sil / 3_600_000:.1f}h")
            return True
        log(f"liq_gap: episódio em curso ({sil / 3_600_000:.1f}h) — já alertado")
        return False
    if open_start is not None:
        sub["open_gap_start_ms"] = None
        save_shared_state(shared)
        log("liq_gap: feed retomou — episódio fechado, re-armado")
        return False
    if sil is not None:
        log(f"liq_gap: ok (último evento há {sil / 3_600_000:.1f}h, "
            f"worst30d={(status.get('worst_gap_ms') or 0) / 3_600_000:.1f}h)")
    else:
        log("liq_gap: sem eventos na janela — nada a medir")
    return False


# ── nightly keep-alive watchdog ───────────────────────────────────────
#
# The scheduled task writes NIGHTLY_STATUS.json every run. If the status
# file goes stale (task disabled, PC asleep, scheduler silently dead),
# every coverage gate keeps "waiting" and nobody notices — the same class
# of invisible failure as the liq gap. Alert once per stale episode.

NIGHTLY_STATUS_PATH = ROOT / "data" / "research" / "overnight_experiments" / "NIGHTLY_STATUS.json"
NIGHTLY_STALE_MS = 40 * 3_600_000  # >40h since last session heartbeat


def check_nightly_keepalive(
    shared: Dict[str, Dict[str, Any]],
    *,
    force: bool = False,
) -> bool:
    sub = shared["nightly_keepalive"]
    now_ms = int(time.time() * 1000)
    age_ms: Optional[int] = None
    try:
        if NIGHTLY_STATUS_PATH.exists():
            payload = json.loads(NIGHTLY_STATUS_PATH.read_text(encoding="utf-8"))
            gen = payload.get("generated_ms")
            if isinstance(gen, (int, float)):
                age_ms = now_ms - int(gen)
    except Exception as exc:
        log(f"keepalive: status unreadable: {exc}")

    stale = age_ms is None or age_ms > NIGHTLY_STALE_MS
    alerted = sub.get("alerted_since_ms")
    if stale:
        if alerted is None or force:
            sub["alerted_since_ms"] = now_ms
            age_h = (age_ms or 0) / 3_600_000
            sub["runs"].append({
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "status_age_h": round(age_h, 1) if age_ms is not None else None,
            })
            save_shared_state(shared)
            notifier = build_alert_notifier()
            if notifier is not None:
                try:
                    asyncio.run(asyncio.wait_for(notifier.send(
                        "⚠️ <b>NIGHTLY KEEP-ALIVE</b>\n"
                        f"NIGHTLY_STATUS.json tem <b>{age_h:.1f}h</b> "
                        f"(limiar {NIGHTLY_STALE_MS // 3_600_000}h) — a task "
                        "agendada não correu. Os gates forward estão parados.",
                        "warning"), timeout=15))
                except Exception as exc:  # noqa: BLE001
                    log(f"keepalive: notify failed (best-effort): {exc}")
            log(f"keepalive: ALERT — status stale {age_h:.1f}h")
            return True
        log(f"keepalive: episódio em curso — já alertado")
        return False
    if alerted is not None:
        sub["alerted_since_ms"] = None
        save_shared_state(shared)
        log("keepalive: nightly retomou — episódio fechado, re-armado")
        return False
    log(f"keepalive: ok (status há {(age_ms or 0) / 3_600_000:.1f}h)")
    return False


# ── overnight run staleness watchdog ──────────────────────────────────
#
# nightly_keepalive covers the >40h "task never ran" case. This is the
# tighter tripwire for the cron-window guard (2026-10-09): if the Mac
# sleeps through the 05:00 boundary the delayed pm2 fire *skips* by
# design, so a missed night pages by the 12:45 watchdogs run.
# Signal = NIGHTLY_STATUS.json ``last_ok_ms`` — written only by a session
# that completed rc==0 (carry-forward survives lock-skip/REFUSED/failed
# writes). ``generated_ms`` is touched by EVERY writer path including
# failures, so it is only the legacy fallback until the first post-upgrade
# write; the source is suffixed in the log line while the fallback lasts.
# Experiment artifacts are deliberately NOT consulted: their mtime can be
# bumped by any rsync/regen/touch and would mask a missed night.
# Missing/unreadable status counts as stale.
# Edge-triggered both ways: alert on ok->stale, recovery note on stale->ok.
#
# Session-failure check (2026-12-19, bots-01 finding): a nightly session
# that RUNS but exits rc!=0 refreshes ``generated_ms`` every night, so the
# staleness path stays green forever when no rc==0 session ever wrote
# ``last_ok_ms`` — the iv_thresholds mount failure ran undetected for ~8
# weeks that way. When the status file is fresh, ``last_session`` is
# authoritative: returncode != 0 (or timed_out) is a FAILED night, not a
# silent one — it pages once per failure episode with its own state key
# (``fail_alerted_since_ms``) and sends a recovery note when a session
# completes rc==0. A missing ``last_session`` (nothing-READY night) is not
# a failure and closes an open episode silently. The failure path is only
# evaluated while the file itself is fresh — an old failed session in a
# stale file belongs to the staleness episode, not to a new failure.

OVERNIGHT_STALE_MS = 26 * 3_600_000


def check_overnight_stale(
    shared: Dict[str, Dict[str, Any]],
    *,
    force: bool = False,
) -> bool:
    """Alert once per missed-night episode; notify again on recovery."""
    sub = shared["overnight_stale"]
    now_ms = int(time.time() * 1000)
    age_ms: Optional[int] = None
    src = "none"
    last_reason = ""
    last_session: Any = None
    gen_age_ms: Optional[int] = None
    state_token = ""
    try:
        if NIGHTLY_STATUS_PATH.exists():
            payload = json.loads(NIGHTLY_STATUS_PATH.read_text(encoding="utf-8"))
            last_reason = str(payload.get("reason") or "")
            last_session = payload.get("last_session")
            state_token = str(payload.get("state") or "")
            gen = payload.get("generated_ms")
            if isinstance(gen, (int, float)):
                gen_age_ms = now_ms - int(gen)
            ok_ms = payload.get("last_ok_ms")
            if isinstance(ok_ms, (int, float)):
                age_ms = now_ms - int(ok_ms)
                src = "last_ok_ms"
            elif gen_age_ms is not None:
                age_ms = gen_age_ms
                src = "generated_ms(fallback)"
    except Exception as exc:
        log(f"overnight_stale: status unreadable: {exc}")

    # ── session failure: ran but exited rc!=0 (or timed out) ───────────
    file_fresh = gen_age_ms is not None and gen_age_ms <= OVERNIGHT_STALE_MS
    session_failed = False
    session_ok = False
    sess_rc: Any = None
    if file_fresh and isinstance(last_session, dict):
        sess_rc = last_session.get("returncode")
        timed_out = bool(last_session.get("timed_out"))
        session_failed = sess_rc not in (0, None) or timed_out
        session_ok = sess_rc == 0 and not timed_out
    fail_alerted = sub.get("fail_alerted_since_ms")
    if session_failed and file_fresh:
        if fail_alerted is None or force:
            sub["fail_alerted_since_ms"] = now_ms
            family = str(last_session.get("family") or "?")
            duration = last_session.get("duration_s")
            sub["runs"].append({
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "kind": "session_failed",
                "family": family,
                "returncode": sess_rc,
                "timed_out": bool(last_session.get("timed_out")),
                "reason": last_reason or None,
            })
            save_shared_state(shared)
            notifier = build_alert_notifier()
            if notifier is not None:
                try:
                    asyncio.run(asyncio.wait_for(notifier.send(
                        "⚠️ <b>OVERNIGHT FALHOU</b>\n"
                        f"A corrida das 05:00 executou mas saiu com "
                        f"<b>exit {sess_rc}</b> — família "
                        f"<code>{family}</code>"
                        + (f", {duration}s" if duration is not None else "")
                        + ". Não é silêncio: a sessão correu e falhou. "
                        f"Estado: <code>{last_reason or 'n/d'}</code>. "
                        "Verificar mounts/DB do container overnight.",
                        "warning"), timeout=15))
                except Exception as exc:  # noqa: BLE001
                    log(f"overnight_stale: failure notify failed (best-effort): {exc}")
            log(f"overnight_stale: ALERT — sessão falhou rc={sess_rc} "
                f"family={family!r} reason={last_reason!r}")
            return True
        log("overnight_stale: episódio de falha em curso — já alertado")
        return False
    if fail_alerted is not None and not session_failed:
        sub["fail_alerted_since_ms"] = None
        save_shared_state(shared)
        if session_ok:
            notifier = build_alert_notifier()
            if notifier is not None:
                try:
                    asyncio.run(asyncio.wait_for(notifier.send(
                        "✅ <b>OVERNIGHT RECUPEROU</b>\n"
                        "Sessão completou rc==0 — o episódio de falha do "
                        "overnight fechou.", "info"), timeout=15))
                except Exception as exc:  # noqa: BLE001
                    log(f"overnight_stale: fail-recovery notify failed: {exc}")
            log("overnight_stale: sessão rc==0 — episódio de falha fechado, re-armado")
        else:
            log("overnight_stale: sem sessão falhada no último estado — "
                "episódio de falha fechado em silêncio")

    stale = age_ms is None or age_ms > OVERNIGHT_STALE_MS
    if state_token == "idle" and file_fresh:
        # Owner 2026-12-19: zero READY entries means rc=0 + idle IS the
        # correct nightly outcome — never a missed night, however ancient
        # the carried-forward last_ok_ms is. Silence (stale file) still alerts.
        stale = False
    alerted = sub.get("alerted_since_ms")
    if stale:
        if alerted is None or force:
            sub["alerted_since_ms"] = now_ms
            age_h = (age_ms or 0) / 3_600_000
            sub["runs"].append({
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "status_age_h": round(age_h, 1) if age_ms is not None else None,
                "source": src,
                "reason": last_reason or None,
            })
            save_shared_state(shared)
            notifier = build_alert_notifier()
            if notifier is not None:
                try:
                    asyncio.run(asyncio.wait_for(notifier.send(
                        "⚠️ <b>OVERNIGHT STALE</b>\n"
                        f"NIGHTLY_STATUS.json tem <b>{age_h:.1f}h</b> "
                        f"(limiar {OVERNIGHT_STALE_MS // 3_600_000}h) — a "
                        "corrida das 05:00 não produziu output. "
                        f"Último estado: <code>{last_reason or 'n/d'}</code> "
                        f"[{src}]. Verificar cron guard / Mac sleep / pm2.",
                        "warning"), timeout=15))
                except Exception as exc:  # noqa: BLE001
                    log(f"overnight_stale: notify failed (best-effort): {exc}")
            log(f"overnight_stale: ALERT — sem output há {age_h:.1f}h "
                f"[{src}] reason={last_reason!r}")
            return True
        log("overnight_stale: episódio em curso — já alertado")
        return False
    if alerted is not None:
        sub["alerted_since_ms"] = None
        save_shared_state(shared)
        notifier = build_alert_notifier()
        if notifier is not None:
            try:
                asyncio.run(asyncio.wait_for(notifier.send(
                    "✅ <b>OVERNIGHT RECUPEROU</b>\n"
                    f"NIGHTLY_STATUS.json fresco ({(age_ms or 0) / 3_600_000:.1f}h) — "
                    "a corrida das 05:00 voltou.", "info"), timeout=15))
            except Exception as exc:  # noqa: BLE001
                log(f"overnight_stale: recovery notify failed: {exc}")
        log("overnight_stale: overnight retomou — episódio fechado, re-armado")
        return False
    log(f"overnight_stale: ok (último output há "
        f"{(age_ms or 0) / 3_600_000:.1f}h) [{src}]")
    return False


# ── bot process liveness watchdog ─────────────────────────────────────
#
# Every other watchdog monitors DATA produced by the bot — none watched the
# PROCESS. On 2026-09-16 the bot was killed ~02:20 (clean exit, no
# traceback, likely console close) and stayed down ~16h: bias samples, L2
# snapshots, liq feed and the dashboard all silently stopped while the
# nightly keepalive kept reporting "ok" (it watches NIGHTLY_STATUS.json,
# written by the scheduler, not the bot). This watch closes that gap:
#
#   * ``data/live/bot.lock`` exists + PID dead     -> ALERT (died mid-run,
#     lock leaked — exactly the 09-16 signature)
#   * lock exists + PID alive + bot.log silent >15min -> ALERT (hung:
#     process present, event loop not logging)
#   * lock missing                                 -> bot stopped cleanly
#     (release_instance_lock ran) -> not our business, no alert
#
# Edge-triggered like liq_gap: alert once per episode, re-arm on recovery.

BOT_LOCK_PATH = ROOT / "data" / "live" / "bot.lock"
BOT_LOG_PATH = ROOT / "logs" / "bot.log"
BOT_LOG_STALE_MS = 15 * 60_000  # healthy bot logs every few seconds


def bot_alive_status() -> Dict[str, Any]:
    """Process + log-freshness verdict for the trading bot."""
    now_ms = int(time.time() * 1000)
    out: Dict[str, Any] = {
        "lock_present": BOT_LOCK_PATH.exists(),
        "lock_pid": None,
        "pid_alive": None,
        "log_age_ms": None,
    }
    if BOT_LOG_PATH.exists():
        try:
            out["log_age_ms"] = now_ms - int(BOT_LOG_PATH.stat().st_mtime * 1000)
        except OSError:
            pass
    if not out["lock_present"]:
        return out
    try:
        out["lock_pid"] = int(BOT_LOCK_PATH.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        out["lock_pid"] = None
    if out["lock_pid"]:
        out["pid_alive"] = _pid_alive(out["lock_pid"])
    return out


def notify_bot_down(status: Dict[str, Any], reason: str) -> None:
    notifier = build_alert_notifier()
    if notifier is None:
        log("bot_alive: alert skipped — no notifier")
        return
    log_h = (status.get("log_age_ms") or 0) / 3_600_000
    msg = (
        f"🚨 <b>BOT DOWN — {reason}</b>\n"
        f"lock PID: {status.get('lock_pid')} (alive={status.get('pid_alive')}) · "
        f"bot.log silence: {log_h:.2f}h\n"
        f"Feeds de dados (bias/L2/liq) e o dashboard param com o processo. "
        f"Relançar: <code>python run_with_recovery.py --mode paper</code>"
    )
    try:
        asyncio.run(asyncio.wait_for(notifier.send(msg, "error"), timeout=15))
        log("bot_alive: alert sent")
    except Exception as exc:  # noqa: BLE001
        log(f"bot_alive: notify failed (best-effort): {exc}")


def check_bot_alive(
    shared: Dict[str, Dict[str, Any]],
    *,
    force: bool = False,
) -> bool:
    """Alert once per bot-down episode; re-arm when the process recovers."""
    sub = shared["bot_alive"]
    status = bot_alive_status()
    alerted = sub.get("alerted_since_ms")

    if not status["lock_present"]:
        if alerted is not None:
            sub["alerted_since_ms"] = None
            save_shared_state(shared)
        log("bot_alive: sem lock — bot parado limpo (não é episódio)")
        return False

    pid, alive, log_age = (
        status["lock_pid"], status["pid_alive"], status["log_age_ms"])
    reason: Optional[str] = None
    if pid and alive is False:
        reason = "processo morto (lock stale)"
    elif alive and log_age is not None and log_age > BOT_LOG_STALE_MS:
        reason = f"processo vivo mas log mudo há {log_age / 60_000:.0f}min"

    if reason is not None:
        if alerted is None or force:
            sub["alerted_since_ms"] = int(time.time() * 1000)
            sub["runs"].append({
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "reason": reason,
                "lock_pid": pid,
                "log_age_min": round((log_age or 0) / 60_000, 1)
                if log_age is not None else None,
            })
            save_shared_state(shared)
            notify_bot_down(status, reason)
            log(f"bot_alive: ALERT — {reason} (pid={pid})")
            return True
        log(f"bot_alive: episódio em curso ({reason}) — já alertado")
        return False

    if alerted is not None:
        sub["alerted_since_ms"] = None
        save_shared_state(shared)
        log("bot_alive: bot recuperou — episódio fechado, re-armado")
        return False
    log(f"bot_alive: ok (pid={pid}, log há "
        f"{(log_age or 0) / 60_000:.1f}min)")
    return False


GATE_FUNCS = {
    "top_trader_bias": "check_bias",
    "liquidation_flush": "check_flush",
    "iv_gate_shadow": "check_iv_gate",
    "feed_age_creep": "check_creeping_age",
    "feed_cadence": "check_cadence_degrading",
    "liq_feed_gap": "check_liq_gap",
    "nightly_keepalive": "check_nightly_keepalive",
    "overnight_stale": "check_overnight_stale",
    "bot_alive": "check_bot_alive",
}


def check_all(
    shared: Dict[str, Dict[str, Any]], *, force: bool = False,
    only: Optional[List[str]] = None,
) -> Dict[str, bool]:
    """Run the gates once. ``only`` restricts to a subset (the 15-min
    bot-alive task runs ``--only bot_alive`` so process death is caught in
    <=15min while the full 6h sweep stays on its own schedule)."""
    results: Dict[str, bool] = {}
    for wd in WATCHDOG_IDS:
        if only and wd not in only:
            continue
        results[wd] = globals()[GATE_FUNCS[wd]](shared, force=force)
    return results


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--once", action="store_true",
                    help="single check of both gates, then exit")
    ap.add_argument("--force", action="store_true",
                    help="run both probes now regardless of progress (smoke test / manual)")
    ap.add_argument("--hours", type=float, default=CHECK_HOURS,
                    help="check interval hours (daemon mode)")
    ap.add_argument("--only", default=None,
                    help="comma-separated watchdog ids to run (e.g. --only bot_alive)")
    args = ap.parse_args()
    only = [s.strip() for s in args.only.split(",") if s.strip()] if args.only else None
    if only:
        unknown = [s for s in only if s not in WATCHDOG_IDS]
        if unknown:
            log(f"unknown watchdog ids in --only: {unknown} "
                f"(known: {list(WATCHDOG_IDS)})")
            return 2

    log("=== research watchdog supervisor "
        f"(bias >= {BIAS_TARGET_DATES} datas, flush >= {FLUSH_TARGET_DAYS}d real, "
        f"iv >= {IV_TARGET_CLOSED} closed com decisão, "
        f"creep >= {CREEP_MIN_DAYS}d de escada no max diário, "
        f"cadence DEGRADING (rec mediana > p99 histórico), "
        f"liq_gap > {LIQ_GAP_ALERT_MS // 3_600_000}h silêncio, "
        f"overnight_stale > {OVERNIGHT_STALE_MS // 3_600_000}h sem output, "
        f"bot_alive lock+{BOT_LOG_STALE_MS // 60_000}min log, "
        f"check a cada {args.hours:.0f}h) ===")
    if not _run_lock_acquired():
        log("watchdog supervisor: another run holds the lock — skipping")
        return 0
    try:
        shared = load_shared_state()
        # Always persist the canonical shared file (fresh or migrated) so
        # the dashboard reads the same single source of truth from day one.
        save_shared_state(shared)
        if args.once:
            check_all(shared, force=args.force, only=only)
            return 0
        while True:
            check_all(shared, force=False, only=only)
            time.sleep(args.hours * 3600)
    finally:
        _run_lock_release()


if __name__ == "__main__":
    raise SystemExit(main())
