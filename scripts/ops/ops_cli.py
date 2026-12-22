"""ops_cli — consolidated operations snapshot for the bots-01 deployment.

One command replaces the handful of ad-hoc sqlite3/docker invocations the
operator types when answering "is everything alive?". Read-only by
construction: every database opens mode=ro, nothing is written, no
containers are touched — safe to run any time, including during trading.

Subcommands:
    status   system-wide health: candle feed freshness, shadow/research
             ledger heartbeats, LF recorder cadence, disk usage of the
             data volume
    lf       Liquidate.Fun experiment snapshot: per-model state/NAV/PnL,
             open positions, decision volume in the last 24 h, theta
             calibration state, experiment clock

Paths default to the production layout (/srv/hl/data) and fall back to the
repo-relative data/ tree for local use; override with --data-root.

Usage:
    python scripts/ops/ops_cli.py status [--data-root PATH]
    python scripts/ops/ops_cli.py lf [--data-root PATH]
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

MS_MIN = 60_000
MS_HOUR = 3_600_000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _ro(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3.0)


def _scalar(db: Path, sql: str, args=()):
    try:
        con = _ro(db)
        try:
            row = con.execute(sql, args).fetchone()
            return row[0] if row else None
        finally:
            con.close()
    except sqlite3.Error:
        return None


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


def _age_str(ms_ago) -> str:
    if ms_ago is None:
        return "—"
    if ms_ago < 0:
        ms_ago = 0
    minutes = ms_ago // MS_MIN
    if minutes < 90:
        return f"{minutes}min"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h{minutes % 60:02d}"
    return f"{hours // 24}d{hours % 24}h"


def _fmt_state(age_ms, fresh_ms) -> str:
    if age_ms is None:
        return "SEM DADOS"
    return "ok" if age_ms < fresh_ms else f"STALE {_age_str(age_ms)}"


def _find_root(cli_root: str | None) -> Path:
    if cli_root:
        return Path(cli_root)
    prod = Path("/srv/hl/data")
    if prod.exists():
        return prod
    return Path(__file__).resolve().parents[2] / "data"


def cmd_status(root: Path) -> int:
    now = _now_ms()
    print(f"ops status — {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}"
          f"  (root: {root})")
    print()

    # candle feed — ground truth for the main bot loop
    live_db = root / "live" / "bot.db"
    latest = _scalar(live_db, "SELECT MAX(timestamp_ms) FROM candles_1m")
    age = (now - int(latest)) if latest else None
    print(f"  bot candles_1m        {_fmt_state(age, 5 * MS_MIN):18s}"
          f" (última vela há {_age_str(age)})")

    # shadow/research heartbeats — (label, db, table.key)
    heartbeats = [
        ("resmom-shadow", root / "research" / "resmom_shadow.db",
         "SELECT v FROM resmom_meta WHERE k='hb_ts_ms'", 2 * MS_HOUR),
        ("carry-shadow", root / "research" / "carry_shadow.db",
         "SELECT value FROM meta WHERE key='heartbeat_ms'", 2 * MS_HOUR),
        ("latency-probe", root / "research" / "latency_probe.db",
         "SELECT v FROM probe_meta WHERE k='hb_ts_ms'", 2 * MS_HOUR),
    ]
    for label, db, sql, fresh in heartbeats:
        if not db.exists():
            print(f"  {label:20s}  — (db ausente)")
            continue
        hb = _scalar(db, sql)
        age = (now - int(hb)) if hb else None
        print(f"  {label:20s}  {_fmt_state(age, fresh):18s} (hb há {_age_str(age)})")

    # LF recorder — snapshot cadence 10 min
    rec = root / "liquidatefun" / "recorder.db"
    if rec.exists():
        latest = _scalar(rec, "SELECT MAX(ts_fetch_ms) FROM snapshot_cycles")
        age = (now - int(latest)) if latest else None
        print(f"  lf-recorder           {_fmt_state(age, 30 * MS_MIN):18s}"
              f" (snapshot há {_age_str(age)})")
    else:
        print("  lf-recorder           — (recorder.db ausente)")

    # disk usage of the data volume
    try:
        usage = shutil.disk_usage(str(root if root.exists() else root.anchor))
        pct = usage.used / usage.total * 100
        print(f"  disco                 {pct:.0f}% usado"
              f" ({usage.free / 1e9:.1f} GB livres)")
    except OSError:
        pass
    return 0


def cmd_lf(root: Path) -> int:
    now = _now_ms()
    lf = root / "liquidatefun"
    paper = lf / "paper.db"
    print(f"ops lf — {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}")
    print()
    if not paper.exists():
        print(f"  paper.db ausente em {paper} — experiência ainda não correu?")
        return 1

    # experiment clock
    start_path = lf / "experiment_start.json"
    if start_path.exists():
        try:
            start = json.loads(start_path.read_text(encoding="utf-8"))
            t0 = start.get("first_trade_ts_ms") or start.get("ts_ms")
            if t0:
                elapsed = (now - int(t0)) / MS_HOUR / 24
                print(f"  relógio da experiência: dia {elapsed:.1f} de 90")
        except (ValueError, OSError):
            pass
    else:
        print("  experiment_start.json ausente — experiência em dry (gate fechado)")

    # thetas
    thetas = lf / "thetas.json"
    if thetas.exists():
        try:
            th = json.loads(thetas.read_text(encoding="utf-8"))
            t1 = (th.get("theta1") or {}).get("BTC")
            print(f"  thetas: ativo (θ1 BTC={t1})")
        except (ValueError, OSError):
            print("  thetas.json presente mas ilegível")
    else:
        print("  thetas: AUSENTE — modelos em awaiting_calibration/dry")

    print()
    print(f"  {'modelo':7s} {'estado':12s} {'NAV':>10s} {'realiz.':>9s}"
          f" {'n_indep':>7s} {'posições':>8s} {'decisões 24h':>12s}")
    states = _rows(paper, "SELECT * FROM lf_model_state ORDER BY model")
    for st in states:
        model = st["model"]
        nav_row = _rows(paper,
                        "SELECT nav, realized FROM lf_nav WHERE model=?"
                        " ORDER BY ts_ms DESC LIMIT 1", (model,))
        nav = f"${nav_row[0]['nav']:,.2f}" if nav_row else "—"
        realized = (f"${nav_row[0]['realized']:,.2f}" if nav_row else "—")
        open_n = _scalar(paper,
                         "SELECT COUNT(*) FROM lf_positions"
                         " WHERE model=? AND status='open'", (model,))
        dec24 = _scalar(paper,
                        "SELECT COUNT(*) FROM lf_decisions WHERE model=?"
                        " AND ts_ms > ?", (model, now - 24 * MS_HOUR))
        # independent closed trades: no time overlap inside the same symbol
        trades = _rows(paper,
                       "SELECT symbol, entry_ts_ms, exit_ts_ms FROM lf_trades"
                       " WHERE model=? AND dry=0 ORDER BY entry_ts_ms", (model,))
        n_indep = 0
        last_exit_by_symbol = {}
        for t in trades:
            if int(t["entry_ts_ms"]) >= int(last_exit_by_symbol.get(t["symbol"], -1)):
                n_indep += 1
            last_exit_by_symbol[t["symbol"]] = max(
                int(last_exit_by_symbol.get(t["symbol"], -1)), int(t["exit_ts_ms"]))
        print(f"  {model:7s} {st['state']:12s} {nav:>10s} {realized:>9s}"
              f" {n_indep:>7d} {open_n or 0:>8d} {dec24 or 0:>12d}")
    if not states:
        print("  (sem linhas em lf_model_state)")

    # open positions detail
    positions = _rows(paper,
                      "SELECT model, symbol, side, entry_ts_ms, entry_price"
                      " FROM lf_positions WHERE status='open'"
                      " ORDER BY model, symbol")
    if positions:
        print()
        print("  posições abertas:")
        for pos in positions:
            age = _age_str(now - int(pos["entry_ts_ms"]))
            print(f"    {pos['model']} {pos['symbol']} {pos['side']}"
                  f" @ {pos['entry_price']:.2f} (há {age})")
    return 0


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass  # Windows cp1252 consoles and piped outputs
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["status", "lf"])
    parser.add_argument("--data-root", default=None,
                        help="override the data root (default: /srv/hl/data"
                             " when present, else repo data/)")
    args = parser.parse_args(argv)
    root = _find_root(args.data_root)
    if args.command == "status":
        return cmd_status(root)
    return cmd_lf(root)


if __name__ == "__main__":
    sys.exit(main())
