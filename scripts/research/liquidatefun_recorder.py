#!/usr/bin/env python
"""Liquidate.Fun recorder daemon — Phase 2, collection only, zero trades.

Runs forever: snapshot 10 min/coin, hl_orders 15 min/coin, carry hourly,
health hourly (frozen prereg Revisão 3, §7.5: 816 projected calls/day
against the 850/day collect sub-cap). Keys come from vault/env only.

Usage:
    python scripts/research/liquidatefun_recorder.py [--db data/liquidatefun/recorder.db]
    python scripts/research/liquidatefun_recorder.py --once   # one due pass, then exit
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
    parser.add_argument("--db", default="data/liquidatefun/recorder.db")
    parser.add_argument("--once", action="store_true",
                        help="run one due pass and exit (smoke test)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logger = logging.getLogger("liquidatefun_recorder")

    from src.research.liquidatefun.client import LiquidateFunClient  # noqa: PLC0415
    from src.research.liquidatefun.recorder import Recorder  # noqa: PLC0415

    client = LiquidateFunClient(consumer="collect", timeout_s=20.0, max_retries=2)
    recorder = Recorder(client, db_path=Path(args.db))
    try:
        if args.once:
            n = recorder.run_once()
            logger.info("--once pass done: %d jobs executed", n)
            return 0
        recorder.run_forever()
        return 0
    except KeyboardInterrupt:
        logger.info("recorder stopped by signal")
        return 0
    finally:
        recorder.close()


if __name__ == "__main__":
    sys.exit(main())
