#!/usr/bin/env python
"""Liquidate.Fun M6 — event-driven paper-trading agent (Emenda 5).

TWO LOOPS in one process, strictly separated:
- vigil (deterministic): every minute collects compact public-HL metrics,
  scans SL/TP/hold through paper.py's shared exit path, updates NAV/state and
  records percentile events. This loop never calls Marin;
- decisions: regular 5-minute slots reusing the experiment's ``next_eval_ms``
  schedule, plus queued event decisions. At most one Marin call exists at any
  instant; an event arriving during a call is evaluated after it.

M6 writes only data/liquidatefun/m6/m6.db plus shared paper-ledger rows with
model='M6' and zero real orders. A third loop collects the Liquidate.Fun
context sources (Emenda 2, consumer ``m6``, 500 calls/day inside the shared
1500/day cap): news every 15 minutes, catalysts and per-coin context hourly,
plus flow/hl_stops fetched in parallel only when an event decision fires.
The process refuses to boot outside paper mode. Without a valid
``data/liquidatefun/m6_start.json`` it remains dry: decisions/cost are
recorded, positions never open.

Usage:
    python scripts/research/run_liquidatefun_m6.py
    python scripts/research/run_liquidatefun_m6.py --once          # one vigil, zero Marin calls
    python scripts/research/run_liquidatefun_m6.py --decide-once   # vigil + one regular decision (Marin cost)
    python scripts/research/run_liquidatefun_m6.py --benchmark     # B1/B2 evidence for the current book
"""
from __future__ import annotations

import argparse
import logging
import queue
import sys
import threading
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

logger = logging.getLogger("liquidatefun_m6")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="config/settings.yaml")
    parser.add_argument("--db", default="data/liquidatefun/paper.db")
    parser.add_argument("--m6-db", default="data/liquidatefun/m6/m6.db")
    parser.add_argument("--recorder-db", default="data/liquidatefun/recorder.db")
    parser.add_argument("--bot-db", default="data/live/bot.db")
    parser.add_argument("--start-path", default="data/liquidatefun/experiment_start.json")
    parser.add_argument("--m6-start-path", default="data/liquidatefun/m6_start.json")
    parser.add_argument("--prompt", default="prompts/lf_agent_m6_v2.md")
    parser.add_argument("--once", action="store_true",
                        help="run one minute vigil and exit; zero Marin calls")
    parser.add_argument("--decide-once", action="store_true",
                        help="run one vigil plus one regular Marin decision and exit")
    parser.add_argument("--benchmark", action="store_true",
                        help="compute the M6 benchmark verdict and exit")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    try:
        import yaml  # noqa: PLC0415
        config = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
    except Exception as exc:
        logger.error("config unreadable: %s — refusing (fail-closed)", type(exc).__name__)
        return 2

    from src.research.liquidatefun.daemon import assert_paper_only, next_eval_ms  # noqa: PLC0415
    try:
        assert_paper_only(config)
    except SystemExit as exc:
        logger.error("%s", exc)
        return 2

    from src.research.liquidatefun.paper import PaperLedger  # noqa: PLC0415
    from src.research.liquidatefun.m6.engine import M6Engine, next_watch_ms  # noqa: PLC0415
    from src.research.liquidatefun.m6.store import M6Store  # noqa: PLC0415

    def build_engine(shared_queue=None, lf_collector=None):
        ledger = PaperLedger(db_path=Path(args.db))
        store = M6Store(db_path=Path(args.m6_db))
        engine = M6Engine(
            ledger=ledger, store=store,
            recorder_db=Path(args.recorder_db), bot_db=Path(args.bot_db),
            start_path=Path(args.start_path), m6_start_path=Path(args.m6_start_path),
            prompt_path=Path(args.prompt), event_queue=shared_queue,
            lf_collector=lf_collector)
        return engine, store, ledger

    def build_lf_collector(store):
        """LfContextCollector for one thread's store. The event client allows
        a single attempt inside the 5-second event budget (Emenda 2.B); the
        scheduled client keeps the default retry policy — slots are sparse
        and the cap accounting is identical either way."""
        from src.research.liquidatefun.client import LiquidateFunClient  # noqa: PLC0415
        from src.research.liquidatefun.m6.lf_context import LfContextCollector  # noqa: PLC0415
        scheduled_client = LiquidateFunClient(consumer="m6")
        event_client = LiquidateFunClient(consumer="m6", timeout_s=4.5,
                                          max_retries=0)
        return LfContextCollector(client=scheduled_client, event_client=event_client,
                                  store=store)

    if args.once or args.decide_once or args.benchmark:
        engine, store, ledger = build_engine()
        try:
            if args.benchmark:
                result = engine._run_benchmark()
                print(result)
                return 0 if result is not None else 1
            summary = engine.run_watch_cycle()
            logger.info("M6 vigil done: %s", summary)
            print(summary)
            if args.decide_once:
                out = engine.run_decision(kind="regular")
                logger.info("M6 decision done: %s", out)
                print(out)
            return 0
        finally:
            engine.close()
            store.close()
            ledger.close()

    # sqlite3 connections are thread-affine. Create schemas once here, then
    # give each thread its own ledger/store/engine objects. WAL serializes the
    # database files; Python objects are never shared across threads.
    for cls, path in ((PaperLedger, Path(args.db)), (M6Store, Path(args.m6_db))):
        bootstrap = cls(db_path=path)
        bootstrap.connect()
        bootstrap.close()

    stop = threading.Event()
    events = queue.Queue()

    def vigil_thread() -> None:
        engine, store, ledger = build_engine(events)
        target = 0
        try:
            while not stop.is_set():
                now = int(time.time() * 1000)
                target = next_watch_ms(max(now, target))
                stop.wait(max(0.0, (target - now) / 1000.0))
                if stop.is_set():
                    break
                try:
                    engine.run_watch_cycle()
                except Exception as exc:  # noqa: BLE001 — a crashed minute never kills vigil
                    logger.error("M6 vigil cycle crashed: %s: %s", type(exc).__name__, exc)
        except Exception as exc:  # noqa: BLE001
            logger.error("M6 vigil thread died: %s: %s", type(exc).__name__, exc)
            stop.set()
        finally:
            engine.close()
            store.close()
            ledger.close()

    def lf_scheduled_thread() -> None:
        """Emenda 2.B: news every 15 minutes, catalysts + per-coin context
        hourly. Runs outside the vigil and decision loops; the collector's
        slot markers make polling cheap and idempotent."""
        store = M6Store(db_path=Path(args.m6_db))
        try:
            collector = build_lf_collector(store)
            while not stop.is_set():
                try:
                    summary = collector.collect_scheduled(int(time.time() * 1000))
                    if summary["collected"] or summary["errors"]:
                        logger.info("M6 lf scheduled collection: %s", summary)
                except Exception as exc:  # noqa: BLE001 — a crashed poll never kills collection
                    logger.error("M6 lf scheduled cycle crashed: %s: %s",
                                 type(exc).__name__, exc)
                stop.wait(20.0)
        except Exception as exc:  # noqa: BLE001
            # context is auxiliary evidence — its death never stops trading;
            # staleness marks the gap in the package
            logger.error("M6 lf scheduled thread died: %s: %s", type(exc).__name__, exc)
        finally:
            store.close()

    def decision_thread() -> None:
        engine, store, ledger = build_engine(events)
        try:
            engine.lf_collector = build_lf_collector(store)
        except Exception as exc:  # noqa: BLE001 — a missing LF key must never block decisions
            logger.error("M6 lf collector unavailable (%s: %s) — events decide without flow/stops",
                         type(exc).__name__, exc)
        try:
            now = int(time.time() * 1000)
            next_regular = next_eval_ms(now)
            while not stop.is_set():
                now = int(time.time() * 1000)
                if now >= next_regular:
                    try:
                        engine.run_decision(kind="regular")
                    except Exception as exc:  # noqa: BLE001 — one bad decision never kills the worker
                        logger.error("M6 regular decision crashed: %s: %s",
                                     type(exc).__name__, exc)
                    next_regular = next_eval_ms(int(time.time() * 1000))
                else:
                    try:
                        engine.process_event_queue()
                    except Exception as exc:  # noqa: BLE001
                        logger.error("M6 event decision crashed: %s: %s",
                                     type(exc).__name__, exc)
                    stop.wait(0.5)
        except Exception as exc:  # noqa: BLE001
            logger.error("M6 decision thread died: %s: %s", type(exc).__name__, exc)
            stop.set()
        finally:
            engine.close()
            store.close()
            ledger.close()

    t_vigil = threading.Thread(target=vigil_thread, name="m6-vigil", daemon=True)
    t_decision = threading.Thread(target=decision_thread, name="m6-decisions", daemon=True)
    t_lf = threading.Thread(target=lf_scheduled_thread, name="m6-lf-context", daemon=True)
    t_vigil.start()
    t_decision.start()
    t_lf.start()
    logger.info("liquidatefun M6 starting — ledger=%s m6db=%s", args.db, args.m6_db)
    try:
        while t_vigil.is_alive() and t_decision.is_alive():
            time.sleep(5.0)
        if not t_vigil.is_alive() or not t_decision.is_alive():
            stop.set()
    except KeyboardInterrupt:
        logger.info("liquidatefun M6 stopped by signal")
    finally:
        stop.set()
        t_vigil.join(timeout=15.0)
        t_decision.join(timeout=15.0)
        t_lf.join(timeout=15.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
