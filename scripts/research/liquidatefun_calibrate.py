#!/usr/bin/env python
"""Liquidate.Fun theta calibration runner — frozen prereg §7.3.

READ-ONLY over data/liquidatefun/recorder.db. Writes a JSON artifact and a
markdown report next to it; NEVER writes to the frozen prereg — the
amendment is the owner's act, this script only produces its numbers.

Usage:
    python scripts/research/liquidatefun_calibrate.py [--db ...] [--out data/liquidatefun/calibration]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

logger = logging.getLogger("liquidatefun_calibrate")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="data/liquidatefun/recorder.db")
    parser.add_argument("--out", default="data/liquidatefun/calibration")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    from src.research.liquidatefun.calibration import (  # noqa: PLC0415
        MIN_WINDOW_DAYS, RATE_BAND, TARGET_RATE, WINDOW_DAYS,
        calibrate, load_calibration_inputs)

    now_ms = int(time.time() * 1000)
    inputs = load_calibration_inputs(Path(args.db), now_ms)
    if inputs.get("error"):
        logger.error("calibração impossível: %s", inputs["error"])
        print(json.dumps({"error": inputs["error"]}, indent=1))
        return 1

    results = calibrate(inputs, now_ms)
    generated = datetime.now(timezone.utc).isoformat()
    payload = {
        "generated_utc": generated,
        "rule": {
            "prereg_section": "§7.3", "window_days": WINDOW_DAYS,
            "min_window_days": MIN_WINDOW_DAYS, "target_rate": TARGET_RATE,
            "rate_band": list(RATE_BAND),
            "tiebreak": "maior theta",
            "returns_used": False,
        },
        "results": {},
    }
    lines = [f"# Calibração θ Liquidate.Fun — {generated}", "",
             "Regra fixa da prereg §7.3 — sem retornos, sem PnL. Isto NÃO é a",
             "emenda: os números abaixo são o insumo da emenda que o dono escreve.",
             ""]
    worst_status = 0
    for key in sorted(results):
        cal = results[key]
        payload["results"][key] = {
            "model": cal.model, "coin": cal.coin, "status": cal.status,
            "theta": cal.theta, "rate_per_day": cal.rate_per_day,
            "entries_simulated": cal.entries_simulated,
            "n_candidates": cal.n_candidates,
            "window_days": cal.window_days, "usable_days": cal.usable_days,
            "coverage_by_day": cal.coverage_by_day, "detail": cal.detail,
        }
        theta_txt = f"{cal.theta:.8f}" if cal.theta is not None else "—"
        rate_txt = f"{cal.rate_per_day:.3f}/dia" if cal.rate_per_day is not None else "—"
        lines.append(f"## {key} — {cal.status}")
        lines.append(f"- θ = {theta_txt} · taxa simulada {rate_txt} "
                     f"({cal.entries_simulated} entradas, {cal.n_candidates} candidatos)")
        lines.append(f"- janela W: {len(cal.window_days)} dias "
                     f"({', '.join(cal.window_days) or '—'})")
        lines.append(f"- utilizáveis: {len(cal.usable_days)} "
                     f"({', '.join(cal.usable_days) or '—'}) · {cal.detail}")
        cov = " ".join(f"{d}:{c:.0%}" for d, c in sorted(cal.coverage_by_day.items()))
        lines.append(f"- cobertura: {cov or '—'}")
        lines.append("")
        if cal.status != "calibrated":
            worst_status = 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    json_path = out_dir / f"calibration_{stamp}.json"
    md_path = out_dir / f"calibration_{stamp}.md"
    json_path.write_text(json.dumps(payload, indent=1, ensure_ascii=False),
                         encoding="utf-8")
    md_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("artefactos: %s · %s", json_path, md_path)
    print(json.dumps({k: v["status"] for k, v in payload["results"].items()},
                     indent=1))
    return worst_status


if __name__ == "__main__":
    sys.exit(main())
