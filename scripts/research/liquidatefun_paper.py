#!/usr/bin/env python
"""Liquidate.Fun paper daemon — Phase 3, models M1–M3 in paper, zero orders.

Reads recorder.db + bot.db read-only, writes only paper.db. Refuses to boot
unless the bot config mode is 'paper' (assert_paper_only, plan §Fase 3).

Usage:
    python scripts/research/liquidatefun_paper.py [--config config/settings.yaml]
    python scripts/research/liquidatefun_paper.py --once   # one cycle, then exit
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="config/settings.yaml")
    parser.add_argument("--db", default="data/liquidatefun/paper.db")
    parser.add_argument("--recorder-db", default="data/liquidatefun/recorder.db")
    parser.add_argument("--bot-db", default="data/live/bot.db")
    parser.add_argument("--once", action="store_true",
                        help="run one evaluation cycle and exit (smoke test)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logger = logging.getLogger("liquidatefun_paper")

    # config load + paper-only guard BEFORE anything else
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

    from src.research.liquidatefun.paper import PaperLedger  # noqa: PLC0415

    ledger = PaperLedger(db_path=Path(args.db))
    daemon = PaperDaemon(ledger, recorder_db=Path(args.recorder_db),
                         bot_db=Path(args.bot_db))
    try:
        if args.once:
            summary = daemon.run_cycle()
            logger.info("--once cycle done: %s", summary)
            return 0
        daemon.run_forever()
        return 0
    except KeyboardInterrupt:
        logger.info("paper daemon stopped by signal")
        return 0
    finally:
        daemon.close()
        ledger.close()


if __name__ == "__main__":
    sys.exit(main())
