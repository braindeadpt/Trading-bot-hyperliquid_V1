#!/usr/bin/env python
"""Liquidate.Fun M5 — autonomous learning agent (Phase 6, frozen prereg §M5).

TWO LOOPS in one process, strictly separated:
- trading (deterministic, our code): every 5-min cycle applies the ACTIVE
  spec to recorded data and decides through paper.py model='M5' — same
  frozen §3 costs, 1 000 USD notional, one position per symbol, the
  experiment_start.json gate, dry without it;
- research (Marin deepseek-v4.1-flash-1214, tool-calling): sessions at
  fixed UTC hours 00:30/07:30/13:00/19:00, max 60 steps, 0.50 USD/day
  ceiling enforced in code (owner decisions 2026-12-22). First session
  is the mandatory-reading startup session.

Isolation (fail-closed): this process writes ONLY data/liquidatefun/m5/
(lf_m5_*/lf_agent_changes tables) plus the shared paper ledger rows with
model='M5' through paper.py's own API. It reads recorder.db/bot.db in
mode=ro, never writes them. It has NO order client, NO vault access beyond
MARIN_API_KEY / LIQUIDATEFUN_API_KEY resolution inside the frozen clients
themselves, and refuses to boot unless the bot config mode is exactly
'paper' — same guard as the other experiment daemons.

Usage:
    python scripts/research/run_liquidatefun_m5.py [--config config/settings.yaml]
    python scripts/research/run_liquidatefun_m5.py --once        # one trading cycle, then exit
    python scripts/research/run_liquidatefun_m5.py --benchmark   # Emenda 2 verdict for the current book, then exit
"""
from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

logger = logging.getLogger("liquidatefun_m5")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="config/settings.yaml")
    parser.add_argument("--db", default="data/liquidatefun/paper.db")
    parser.add_argument("--m5-db", default="data/liquidatefun/m5/m5.db")
    parser.add_argument("--recorder-db", default="data/liquidatefun/recorder.db")
    parser.add_argument("--bot-db", default="data/live/bot.db")
    parser.add_argument("--once", action="store_true",
                        help="run one trading cycle and exit")
    parser.add_argument("--benchmark", action="store_true",
                        help="compute the Emenda 2 benchmark verdict and exit")
    parser.add_argument("--no-research", action="store_true",
                        help="trading loop only (research loop disabled)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    try:
        import yaml  # noqa: PLC0415
        config = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
    except Exception as exc:
        logger.error("config unreadable: %s — refusing (fail-closed)", type(exc).__name__)
        return 2

    from src.research.liquidatefun.daemon import assert_paper_only  # noqa: PLC0415
    try:
        assert_paper_only(config)
    except SystemExit as exc:
        logger.error("%s", exc)
        return 2

    from src.research.liquidatefun.paper import PaperLedger  # noqa: PLC0415
    from src.research.liquidatefun.m5.engine import M5TradingEngine  # noqa: PLC0415
    from src.research.liquidatefun.m5.store import M5Store  # noqa: PLC0415

    if args.benchmark or args.once:
        ledger = PaperLedger(db_path=Path(args.db))
        store = M5Store(db_path=Path(args.m5_db))
        engine = M5TradingEngine(
            ledger, store,
            recorder_db=Path(args.recorder_db),
            bot_db=Path(args.bot_db))
        try:
            if args.benchmark:
                result = engine._run_benchmark()
                print(result)
                return 0 if result is not None else 1
            summary = engine.run_cycle()
            logger.info("--once M5 cycle done: %s", summary)
            print(summary)
            return 0
        finally:
            engine.close()
            store.close()
            ledger.close()

    # sqlite3 connections are thread-affine (check_same_thread) — a connection
    # created in one thread cannot be used in another. Each thread therefore
    # builds its OWN ledger/store/engine objects; the threads coordinate
    # through the database files themselves (WAL mode serialises concurrent
    # access across connections), never through shared Python objects.
    #
    # The schemas are created once HERE in the main thread: two threads
    # running the DDL concurrently at first use race and raise
    # OperationalError "database is locked" (reproduced 2026-12-19).
    for cls, path in ((PaperLedger, Path(args.db)), (M5Store, Path(args.m5_db))):
        bootstrap = cls(db_path=path)
        bootstrap.connect()
        bootstrap.close()

    stop = threading.Event()

    def trading_thread() -> None:
        ledger = PaperLedger(db_path=Path(args.db))
        store = M5Store(db_path=Path(args.m5_db))
        engine = M5TradingEngine(
            ledger, store,
            recorder_db=Path(args.recorder_db),
            bot_db=Path(args.bot_db))
        try:
            engine.run_forever(stop_flag=stop.is_set)
        except Exception as exc:  # noqa: BLE001
            logger.error("M5 trading thread died: %s: %s", type(exc).__name__, exc)
            stop.set()
        finally:
            engine.close()
            store.close()
            ledger.close()

    def research_thread() -> None:
        if args.no_research:
            logger.info("M5 research loop disabled (--no-research)")
            return
        ledger = PaperLedger(db_path=Path(args.db))
        store = M5Store(db_path=Path(args.m5_db))
        try:
            from src.research.liquidatefun.marin_client import MarinClient  # noqa: PLC0415
            from src.research.liquidatefun.client import LiquidateFunClient  # noqa: PLC0415
            from src.research.liquidatefun.m5.research import ResearchLoop  # noqa: PLC0415
            # the LF client is constructed with consumer='m5' — the 150/day
            # sub-cap of §7.5/§7.6 is enforced inside the client itself
            lf = LiquidateFunClient(consumer="m5")
            # Owner decision 2026-12-22: 1200 s timeout + a single transport
            # retry — with max_tokens at 64000 a reasoning-heavy answer can
            # legitimately generate for many minutes, and the default 120 s
            # would cut it off. This blocks ONLY this thread: trading runs in
            # t_trade (separate connections, no shared lock) and a research
            # crash never stops it (the except below).
            loop = ResearchLoop(store, ledger, Path(args.recorder_db),
                                Path(args.bot_db),
                                marin=MarinClient(timeout_s=1200, max_retries=1),
                                lf_client=lf)
            loop.run_forever(stop_flag=stop.is_set)
        except Exception as exc:  # noqa: BLE001 — research dying NEVER stops trading
            logger.error("M5 research thread died (trading continues): %s: %s",
                         type(exc).__name__, exc)
        finally:
            store.close()
            ledger.close()

    t_trade = threading.Thread(target=trading_thread, name="m5-trading", daemon=True)
    t_research = threading.Thread(target=research_thread, name="m5-research", daemon=True)
    t_trade.start()
    t_research.start()
    logger.info("liquidatefun M5 starting — ledger=%s m5db=%s", args.db, args.m5_db)
    try:
        while t_trade.is_alive():
            time.sleep(5.0)
    except KeyboardInterrupt:
        logger.info("liquidatefun M5 stopped by signal")
    finally:
        stop.set()
        t_trade.join(timeout=15.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
