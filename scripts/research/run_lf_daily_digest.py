"""run_lf_daily_digest — daily Telegram digest of the Liquidate.Fun experiment.

One message per day answering "how is the experiment doing?" without opening
the dashboard: experiment clock, per-model NAV + 24 h delta + independent
trades + decision volume, open positions, calibration/kill state, recorder
health. Read-only: every database opens mode=ro, nothing is written.

Delivery reuses the bot's AlertNotifier (same credentials, same retry
semantics): TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID from the environment.
``--dry-run`` prints the exact message instead of sending — use it to
verify content before wiring the daily schedule (systemd timer or the
lf-services supervisor).

Usage:
    python scripts/research/run_lf_daily_digest.py --dry-run
    python scripts/research/run_lf_daily_digest.py            # sends
    python scripts/research/run_lf_daily_digest.py --data-root /srv/hl/data
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

logger = logging.getLogger("lf_daily_digest")

MS_HOUR = 3_600_000
MS_DAY = 86_400_000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _ro(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3.0)


def _rows(db: Path, sql: str, args=()):
    try:
        con = _ro(db)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args).fetchall()]
        finally:
            con.close()
    except sqlite3.Error:
        return []


def _scalar(db: Path, sql: str, args=()):
    rows = _rows(db, sql, args)
    if not rows:
        return None
    return list(rows[0].values())[0]


def build_digest(root: Path, now_ms: int | None = None) -> str:
    """Compose the digest message. Pure read + format — no I/O beyond the
    read-only database queries, so the dry-run renders byte-identical output
    to what would be sent."""
    now = now_ms if now_ms is not None else _now_ms()
    lf = root / "liquidatefun"
    paper = lf / "paper.db"
    lines = ["Liquidate.Fun — digest diário"]

    # experiment clock
    start_path = lf / "experiment_start.json"
    if start_path.exists():
        try:
            start = json.loads(start_path.read_text(encoding="utf-8"))
            t0 = start.get("first_trade_ts_ms") or start.get("ts_ms")
            if t0:
                elapsed = (now - int(t0)) / MS_DAY
                lines.append(f"Relógio: dia {elapsed:.1f} / 90")
        except (ValueError, OSError):
            pass
    else:
        lines.append("Experiência em DRY (gate fechado — sem experiment_start.json)")

    if not paper.exists():
        lines.append("paper.db ausente — experiência ainda não correu.")
        return "\n".join(lines)

    # calibration state
    thetas = lf / "thetas.json"
    if not thetas.exists():
        lines.append("Thetas AUSENTES — modelos em awaiting_calibration.")
    else:
        lines.append("Thetas ativos.")

    # per-model block
    states = _rows(paper, "SELECT * FROM lf_model_state ORDER BY model")
    for st in states:
        model = st["model"]
        nav_rows = _rows(paper,
                         "SELECT nav, realized, ts_ms FROM lf_nav WHERE model=?"
                         " ORDER BY ts_ms DESC LIMIT 2", (model,))
        nav_now = nav_rows[0]["nav"] if nav_rows else None
        realized = nav_rows[0]["realized"] if nav_rows else 0.0
        # 24h delta: latest nav minus the newest nav at or before now-24h
        base = _scalar(paper,
                       "SELECT nav FROM lf_nav WHERE model=? AND ts_ms<=?"
                       " ORDER BY ts_ms DESC LIMIT 1", (model, now - MS_DAY))
        delta = (nav_now - base) if (nav_now is not None and base is not None) else None
        open_n = _scalar(paper,
                         "SELECT COUNT(*) FROM lf_positions WHERE model=?"
                         " AND status='open'", (model,)) or 0
        dec24 = _scalar(paper,
                        "SELECT COUNT(*) FROM lf_decisions WHERE model=?"
                        " AND ts_ms>?", (model, now - MS_DAY)) or 0
        trades = _rows(paper,
                       "SELECT symbol, entry_ts_ms, exit_ts_ms FROM lf_trades"
                       " WHERE model=? AND dry=0 ORDER BY entry_ts_ms", (model,))
        n_indep = 0
        last_exit: dict = {}
        for t in trades:
            if int(t["entry_ts_ms"]) >= int(last_exit.get(t["symbol"], -1)):
                n_indep += 1
            last_exit[t["symbol"]] = max(int(last_exit.get(t["symbol"], -1)),
                                         int(t["exit_ts_ms"]))
        closed24 = _scalar(paper,
                           "SELECT COUNT(*) FROM lf_trades WHERE model=?"
                           " AND exit_ts_ms>?", (model, now - MS_DAY)) or 0
        nav_s = f"${nav_now:,.2f}" if nav_now is not None else "—"
        delta_s = f"{delta:+.2f}" if delta is not None else "—"
        lines.append(
            f"{model}: {nav_s} ({delta_s} 24h) · realiz. ${realized:,.2f}"
            f" · {open_n} aberta(s) · {closed24} fechadas/24h"
            f" · {n_indep} indep · {dec24} decisões/24h · estado {st['state']}")

    # recorder health
    rec = lf / "recorder.db"
    if rec.exists():
        latest = _scalar(rec, "SELECT MAX(ts_fetch_ms) FROM snapshot_cycles")
        if latest:
            age_min = (now - int(latest)) // 60_000
            health = "ok" if age_min < 30 else f"STALE ({age_min}min)"
            lines.append(f"Recorder: {health}")
        else:
            lines.append("Recorder: sem snapshots")
    else:
        lines.append("Recorder: db ausente")

    return "\n".join(lines)


async def _send(message: str) -> bool:
    from alerts.notifier import AlertConfig, AlertNotifier
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        logger.error("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID ausentes no ambiente")
        return False
    notifier = AlertNotifier(AlertConfig(
        telegram_bot_token=token, telegram_chat_id=chat, enabled=True))
    await notifier.send(message, level="info", force=True)
    return True


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true",
                        help="print the digest instead of sending it")
    parser.add_argument("--data-root", default=None,
                        help="data root (default: /srv/hl/data when present,"
                             " else repo data/)")
    args = parser.parse_args(argv)

    if args.data_root:
        root = Path(args.data_root)
    elif Path("/srv/hl/data").exists():
        root = Path("/srv/hl/data")
    else:
        root = ROOT / "data"

    message = build_digest(root)
    if args.dry_run:
        print(message)
        return 0
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ok = asyncio.run(_send(message))
    print("digest enviado" if ok else "digest NÃO enviado")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
