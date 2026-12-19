#!/usr/bin/env python
"""Liquidate.Fun M4 agent daemon — fixed Marin judge + paper execution.

One aligned 15-minute cycle: write exactly one lf_agent_decisions row, then
evaluate paper model M4 with the same ledger/kill/maturity/exit machinery as
M1–M3. Reads recorder.db and bot.db read-only through the existing daemon;
writes only paper.db. Never calls the Liquidate.Fun API and never touches an
orders client.

Usage:
    python scripts/research/run_liquidatefun_agent.py [--config config/settings.yaml]
    python scripts/research/run_liquidatefun_agent.py --once   # one current cycle, then exit
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from typing import Optional

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.research.liquidatefun.agent import DECISION_PERIOD_MS  # noqa: E402

logger = logging.getLogger("liquidatefun_agent")


def initial_credit_from_env() -> Optional[float]:
    raw = (os.environ.get("LF_MARIN_INITIAL_CREDIT_USD") or "").strip()
    if not raw:
        return 30.0  # frozen prereg §7.7: initial Marin offer credit shared M4+M5
    try:
        return float(raw)
    except ValueError:
        logger.warning("LF_MARIN_INITIAL_CREDIT_USD invalid — using frozen 30 USD baseline")
        return 30.0


def build_notifier_callable():
    """Best-effort sync adapter over the project AlertNotifier.

    Alert configuration remains in config/env exactly as in the watchdog; a
    missing notifier never blocks or alters the experiment decision row.
    """
    try:
        from src.alerts.notifier import AlertConfig, AlertNotifier  # noqa: PLC0415
        from src.utils.config import load_config  # noqa: PLC0415

        cfg = load_config()
        token = (cfg.get("alerts.telegram_bot_token") or "").strip()
        if not token:
            token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
        chat_id = (cfg.get("alerts.telegram_chat_id") or "").strip()
        if not chat_id:
            chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
        alert_cfg = AlertConfig(
            enabled=bool(cfg.get("alerts.enabled", False)),
            telegram_bot_token=token or None,
            telegram_chat_id=chat_id or None,
            discord_webhook_url=cfg.get("alerts.discord_webhook_url"),
            min_level=cfg.get("alerts.min_level", "info"),
        )
        notifier = AlertNotifier(alert_cfg)
    except Exception as exc:  # noqa: BLE001 — notifier is optional by design
        logger.info("M4 notifier unavailable: %s", type(exc).__name__)
        return None

    def notify(message: str) -> None:
        try:
            asyncio.run(asyncio.wait_for(
                notifier.send(message, level="warning", force=True), timeout=10.0))
        except Exception as exc:  # noqa: BLE001 — best effort only
            logger.warning("M4 notifier send failed: %s", type(exc).__name__)

    return notify


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="config/settings.yaml")
    parser.add_argument("--db", default="data/liquidatefun/paper.db")
    parser.add_argument("--recorder-db", default="data/liquidatefun/recorder.db")
    parser.add_argument("--bot-db", default="data/live/bot.db")
    parser.add_argument("--prompt", default="prompts/lf_agent_v1.md")
    parser.add_argument("--once", action="store_true",
                        help="run the current 15-minute cycle once and exit")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    try:
        import yaml  # noqa: PLC0415
        config = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
    except Exception as exc:
        logger.error("config unreadable: %s — refusing (fail-closed)", type(exc).__name__)
        return 2

    from src.research.liquidatefun.daemon import PaperDaemon, assert_paper_only  # noqa: PLC0415
    try:
        assert_paper_only(config)
    except SystemExit as exc:
        logger.error("%s", exc)
        return 2

    from src.research.liquidatefun.agent import LiquidateFunAgent  # noqa: PLC0415
    from src.research.liquidatefun.marin_client import MarinClient  # noqa: PLC0415
    from src.research.liquidatefun.paper import PaperLedger  # noqa: PLC0415

    db_path = Path(args.db)
    recorder_db = Path(args.recorder_db)
    ledger = PaperLedger(db_path=db_path)
    agent = LiquidateFunAgent(
        MarinClient(),
        db_path=db_path,
        recorder_db=recorder_db,
        prompt_path=Path(args.prompt),
        notifier=build_notifier_callable(),
        initial_credit_usd=initial_credit_from_env(),
    )
    daemon = PaperDaemon(
        ledger,
        recorder_db=recorder_db,
        bot_db=Path(args.bot_db),
        models=("M4",),
    )

    def one_cycle() -> dict:
        decision = agent.decide_once()
        eval_now = int(decision.get("ts_ms") or time.time() * 1000)
        # If the row already existed (restart/manual duplicate), still scan
        # exits/NAV, but do not reuse that LLM decision for another entry.
        summary = daemon.run_cycle(
            eval_now, floor_to_cycle=False,
            agent_cycle_ts_ms=decision["cycle_ts_ms"],
            m4_entries_enabled=decision.get("status") == "written")
        return {"agent": decision, "paper": summary}

    try:
        if args.once:
            summary = one_cycle()
            logger.info("--once M4 cycle done: %s", summary)
            print(summary)
            return 0
        logger.info("liquidatefun M4 agent starting — db=%s recorder=%s",
                    db_path, recorder_db)
        while True:
            now = int(time.time() * 1000)
            next_boundary = (now // DECISION_PERIOD_MS + 1) * DECISION_PERIOD_MS
            # 45 s of collection slack: the recorder wakes every 30 s and the
            # allMids/carry rows must exist before the real decision instant.
            # This stays well inside the amended 70-minute M4 carry window.
            wait = max(1.0, (next_boundary - now) / 1000.0 + 45.0)
            logger.info("next M4 decision cycle in %.1fs", wait)
            time.sleep(wait)
            try:
                summary = one_cycle()
                logger.info("M4 cycle done: %s", summary)
            except Exception as exc:  # noqa: BLE001 — daemon must survive a crashed cycle
                logger.error("M4 cycle crashed: %s: %s", type(exc).__name__, exc)
    except KeyboardInterrupt:
        logger.info("liquidatefun M4 agent stopped by signal")
        return 0
    finally:
        daemon.close()
        agent.close()
        ledger.close()


if __name__ == "__main__":
    sys.exit(main())
