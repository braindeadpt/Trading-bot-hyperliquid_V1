#!/usr/bin/env python
"""One-shot Liquidate.Fun + Marin probe — Phase 1 part B.

Runs the frozen plan's exact probe budget (§Fase 1 parte B): ``/v1/health``
once and ``/v1/snapshot`` once for BTC/ETH/SOL — four Liquidate.Fun calls
total — plus, when ``MARIN_API_KEY`` is present, ONE minimal Marin chat
completion to verify the key, the fixed model id and the real response
shape (the prereg's M4 provider, §7.7). Raw answers land in
``data/liquidatefun/probe/`` (git-ignored); the real field names get
documented in docs/LIQUIDATEFUN_FIELDS.md.

Keys come from vault/environment only — never arguments, never logs. The
script is import-light so it can run on a bare host with only the
``liquidatefun`` package copied next to it (the server probe path).

Usage:
    python scripts/research/liquidatefun_probe.py [--out data/liquidatefun/probe]
    python scripts/research/liquidatefun_probe.py --skip-marin
    python scripts/research/liquidatefun_probe.py --suite orders_carry --skip-marin \
        --out data/liquidatefun/probe2
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if (_REPO_ROOT / "src").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(Path(__file__).resolve().parent) not in sys.path:
    # bare-host layout: the liquidatefun package copied beside this script
    sys.path.insert(0, str(Path(__file__).resolve().parent))

logger = logging.getLogger("liquidatefun_probe")


def _imports():
    try:
        from src.research.liquidatefun.client import (  # noqa: PLC0415
            LiquidateFunClient, OPENAPI_REFERENCE_VERSION)
        from src.research.liquidatefun.marin_client import MarinClient  # noqa: PLC0415
    except ImportError:
        from liquidatefun.client import (  # type: ignore[no-redef]  # noqa: PLC0415
            LiquidateFunClient, OPENAPI_REFERENCE_VERSION)
        from liquidatefun.marin_client import MarinClient  # type: ignore[no-redef]  # noqa: PLC0415
    return LiquidateFunClient, MarinClient, OPENAPI_REFERENCE_VERSION


def _write(out_dir: Path, name: str, payload: dict) -> Path:
    target = out_dir / name
    target.write_text(json.dumps(payload, indent=1, ensure_ascii=False, default=str),
                      encoding="utf-8")
    return target


def _top_keys(payload) -> str:
    if isinstance(payload, dict):
        return ", ".join(sorted(str(k) for k in payload.keys()))
    return type(payload).__name__


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default="data/liquidatefun/probe",
                        help="output directory for raw responses")
    parser.add_argument("--skip-marin", action="store_true",
                        help="skip the single Marin verification call")
    parser.add_argument("--suite", choices=["snapshots", "orders_carry"],
                        default="snapshots",
                        help="snapshots: health + snapshot x3 (Phase 1B); "
                             "orders_carry: health + hl_orders x3 (pct_band 1.0) "
                             "+ carry x3 (Phase 1.1 second probe, 7 calls)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    out_dir = Path(args.out)
    try:
        from src.utils.helpers import validate_safe_path  # noqa: PLC0415
        safe = validate_safe_path(str(out_dir))
        if safe is not None:
            out_dir = safe
    except Exception:
        # bare host without the repo tree — the probe only writes under its
        # own explicit --out directory
        out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    LiquidateFunClient, MarinClient, openapi_ver = _imports()

    run_meta = {
        "probe_started_utc": datetime.now(timezone.utc).isoformat(),
        "openapi_reference_version": openapi_ver,
        "endpoints": [],
        "marin": "skipped",
    }

    client = LiquidateFunClient(timeout_s=20.0, max_retries=2, consumer="collect")

    # ---- Liquidate.Fun: the approved suite's exact calls --------------------
    targets = [("health", "health", None)]
    if args.suite == "snapshots":
        for coin in ("BTC", "ETH", "SOL"):
            targets.append((f"snapshot_{coin}", "snapshot", coin))
    else:
        for coin in ("BTC", "ETH", "SOL"):
            targets.append((f"hl_orders_{coin}", "hl_orders", coin))
        for coin in ("BTC", "ETH", "SOL"):
            targets.append((f"carry_{coin}", "carry", coin))

    endpoint_of = {"health": "/v1/health", "snapshot": "/v1/snapshot",
                   "hl_orders": "/v1/hl_orders", "carry": "/v1/carry"}
    failures = 0
    for name, kind, coin in targets:
        try:
            if kind == "health":
                resp = client.health()
            elif kind == "snapshot":
                resp = client.snapshot(coin)
            elif kind == "hl_orders":
                resp = client.hl_orders(coin, pct_band=1.0)
            else:
                resp = client.carry(coin)
        except Exception as exc:
            failures += 1
            logger.error("%s FAILED: %s: %s", name, type(exc).__name__, exc)
            _write(out_dir, f"{name}.error.json", {
                "error": type(exc).__name__, "message": str(exc),
                "endpoint": endpoint_of[kind], "coin": coin,
                "ts": datetime.now(timezone.utc).isoformat()})
            continue
        _write(out_dir, f"{name}.json", resp.payload)
        run_meta["endpoints"].append({
            "name": name, "endpoint": endpoint_of[kind], "coin": coin,
            "status": resp.status, "as_of": resp.as_of.isoformat(),
            "alerts": len(resp.alerts),
        })
        logger.info("%s ok — as_of=%s alerts=%d keys: %s",
                    name, resp.as_of.isoformat(), len(resp.alerts),
                    _top_keys(resp.payload))

    # ---- Marin: one minimal verification call --------------------------------
    if args.skip_marin:
        logger.info("marin probe skipped by flag")
    else:
        try:
            marin = MarinClient(timeout_s=120.0, max_retries=1)
            answer = marin.chat_completion(
                [{"role": "user", "content":
                  'Reply with exactly this JSON and nothing else: {"ok": true}'}],
                temperature=0.0, max_tokens=2000)
            _write(out_dir, "marin_chat.json", answer.raw)
            run_meta["marin"] = {
                "model": answer.model, "finish_reason": answer.finish_reason,
                "usage": answer.usage,
                "has_reasoning_field": answer.reasoning is not None,
                "content": answer.content[:200],
            }
            logger.info("marin ok — model=%s finish=%s usage=%s reasoning_field=%s",
                        answer.model, answer.finish_reason, answer.usage,
                        answer.reasoning is not None)
        except Exception as exc:
            failures += 1
            logger.error("marin probe FAILED: %s: %s", type(exc).__name__, exc)
            _write(out_dir, "marin_chat.error.json", {
                "error": type(exc).__name__, "message": str(exc),
                "ts": datetime.now(timezone.utc).isoformat()})

    run_meta["probe_finished_utc"] = datetime.now(timezone.utc).isoformat()
    run_meta["liquidatefun_calls_today"] = client.calls_today()
    run_meta["failures"] = failures
    _write(out_dir, "probe_meta.json", run_meta)
    logger.info("probe done — %d failure(s), outputs in %s", failures, out_dir)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
