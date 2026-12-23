"""Dashboard screenshot harness — boots the real Flask app with synthetic
Liquidate.Fun fixture databases (no network, no keys, no paid data) and
captures the Principal view with headless Chromium.

Usage:
    python scripts/manual/dash_screenshot_harness.py --outdir <dir> [--label before]

The fixture is realistic but entirely fabricated: six LF models with states,
open positions, closed trades, NAV series and decisions; fresh recorder mids.
Nothing is written outside the temp fixture dir and --outdir.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import socket
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

MINUTE_MS = 60_000
HOUR_MS = 3_600_000
DAY_MS = 86_400_000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _utc_midnight_ms(now_ms: int) -> int:
    dt = datetime.fromtimestamp(now_ms / 1000, timezone.utc)
    return int(datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp() * 1000)


def build_fixture_lf_dir(base: Path) -> Path:
    """Synthetic but shape-perfect Liquidate.Fun data dir."""
    from src.research.liquidatefun.paper import _SCHEMA

    lf = base / "liquidatefun"
    lf.mkdir(parents=True, exist_ok=True)
    now = _now_ms()
    midnight = _utc_midnight_ms(now)

    # experiment window: started 12 days ago, ends in 33 days
    start_ms = midnight - 12 * DAY_MS
    end_ms = midnight + 33 * DAY_MS
    (lf / "experiment_start.json").write_text(json.dumps({
        "start_date": datetime.fromtimestamp(start_ms / 1000, timezone.utc).strftime("%Y-%m-%d"),
        "window_end": datetime.fromtimestamp(end_ms / 1000, timezone.utc).strftime("%Y-%m-%d"),
        "amendment_commit": "fixture",
    }), encoding="utf-8")
    (lf / "thetas.json").write_text(json.dumps({
        "theta1": {"BTC": 0.0004, "ETH": 0.0005, "SOL": 0.0006},
        "theta2": {"BTC": 0.00046, "ETH": 0.00054, "SOL": 0.00065},
    }), encoding="utf-8")

    con = sqlite3.connect(str(lf / "paper.db"))
    con.row_factory = sqlite3.Row
    con.executescript(_SCHEMA)

    models = ["M1", "M2", "M3", "M4", "M5", "M6"]
    coins = ["BTC", "ETH", "SOL"]
    base_px = {"BTC": 87000.0, "ETH": 2900.0, "SOL": 125.0}
    rng_seed = 42

    def pseudo(i: int, j: int) -> float:
        # deterministic pseudo-random in [-1, 1]
        x = ((rng_seed + i * 7919 + j * 104729) % 1000) / 500.0 - 1.0
        return x

    for mi, model in enumerate(models):
        con.execute(
            "INSERT OR REPLACE INTO lf_model_state (model,state,cause,since_ms,nav_peak,"
            " first_trade_ts_ms,verdict) VALUES (?,?,?,?,?,?,NULL)",
            (model, "running", "a correr", start_ms, 10000.0, start_ms + DAY_MS))
        # closed trades over the past 10 days, some today
        nav = 10000.0
        n_closed = 0
        realized = 0.0
        trade_rows = []
        n_trades = 14 + mi * 2
        for ti in range(n_trades):
            coin = coins[ti % 3]
            side = "long" if (ti + mi) % 2 == 0 else "short"
            entry_px = base_px[coin] * (1 + 0.01 * pseudo(ti, mi))
            qty = 1000.0 / entry_px
            pnl_net = round(14.5 * pseudo(ti + 3, mi + 1), 2)
            # exits spread over past 10 days; last 3 trades exit today
            if ti >= n_trades - 3:
                exit_ts = midnight + (ti - (n_trades - 3)) * 2 * HOUR_MS + 40 * MINUTE_MS
            else:
                exit_ts = now - (n_trades - ti) * 16 * HOUR_MS
            entry_ts = exit_ts - 2 * HOUR_MS
            pnl_gross = pnl_net + 0.9
            exit_px = entry_px + (pnl_gross / qty) * (1 if side == "long" else -1)
            trade_rows.append((
                ti + 1 + mi * 1000, model, coin, side, qty, 1000.0, entry_ts, entry_px, entry_px,
                entry_px * 0.99, entry_px * 1.015, 4 * HOUR_MS,
                exit_ts, exit_px, ["tp", "sl", "time"][ti % 3],
                0.45, 0.45, 0.0, pnl_gross, pnl_net, 0, 0, 0, 0, None, None))
            realized += pnl_net
            n_closed += 1
            nav += pnl_net
            # nav point at each exit
            con.execute(
                "INSERT INTO lf_nav (ts_ms,model,nav,realized,unrealized,n_closed)"
                " VALUES (?,?,?,?,?,?)",
                (exit_ts, model, round(nav, 4), round(realized, 4), 0.0, n_closed))
        con.executemany(
            "INSERT INTO lf_trades (position_id,model,symbol,side,qty,notional_usd,entry_ts_ms,"
            " entry_mid,entry_price,sl_price,tp_price,hold_ms,exit_ts_ms,exit_price,"
            " exit_reason,entry_fee_usd,exit_fee_usd,funding_usd,pnl_gross_usd,"
            " pnl_net_usd,missing_candles,data_gap,data_gap_min,dry,agent_version,detail_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            trade_rows)
        # nav row just before UTC midnight (for daily pnl) and one recent
        nav_midnight = nav - 3.0 * (mi + 1)
        con.execute(
            "INSERT INTO lf_nav (ts_ms,model,nav,realized,unrealized,n_closed)"
            " VALUES (?,?,?,?,?,?)",
            (midnight - 5 * MINUTE_MS, model, round(nav_midnight, 4), round(realized, 4), 0.0, n_closed))
        con.execute(
            "INSERT INTO lf_nav (ts_ms,model,nav,realized,unrealized,n_closed)"
            " VALUES (?,?,?,?,?,?)",
            (now - MINUTE_MS, model, round(nav, 4), round(realized, 4), 0.0, n_closed))
        # decisions in the last 24h
        for di in range(8):
            con.execute(
                "INSERT INTO lf_decisions (ts_ms,model,symbol,decision,signal,theta,dry,cause)"
                " VALUES (?,?,?,?,?,?,0,?)",
                (now - di * 50 * MINUTE_MS, model, coins[di % 3],
                 ["no_signal", "no_entry", "enter"][di % 3], 0.0001, 0.0004,
                 None if di % 3 == 0 else "theta"))

    # open positions for M2 (BTC short) and M4 (SOL short)
    for model, coin, side, qty_mult in (("M2", "BTC", "short", 1.0), ("M4", "SOL", "short", 1.0)):
        entry_px = base_px[coin]
        qty = 1000.0 / entry_px * qty_mult
        con.execute(
            "INSERT INTO lf_positions (model,symbol,side,qty,notional_usd,entry_ts_ms,"
            " entry_mid,entry_price,sl_price,tp_price,entry_fee_usd,funding_usd,"
            " funding_events_json,status) VALUES (?,?,?,?,?,?,?,?,?,?,0.45,0.0,'[]','open')",
            (model, coin, side, qty, 1000.0, now - 90 * MINUTE_MS, entry_px, entry_px,
             entry_px * 1.01, entry_px * 0.985))
    con.commit()
    con.close()

    # recorder.db with fresh mids so unrealized marks render
    rec = sqlite3.connect(str(lf / "recorder.db"))
    rec.execute(
        "CREATE TABLE hl_mids (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_fetch_ms INTEGER,"
        " coin TEXT, mid REAL, ok INTEGER NOT NULL DEFAULT 1, cause TEXT)")
    for coin in coins:
        rec.execute("INSERT INTO hl_mids (ts_fetch_ms,coin,mid,ok) VALUES (?,?,?,1)",
                    (now - 30_000, coin, base_px[coin] * 0.998))
    rec.commit()
    rec.close()
    return lf


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_http(url: str, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(0.25)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--label", default="shot")
    args = ap.parse_args()
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    tmp = Path(tempfile.mkdtemp(prefix="lfshot-"))
    lf_dir = build_fixture_lf_dir(tmp)

    # monkeypatch the LF data dir before any builder runs
    import src.research.paper_trades as pt
    pt._LF_DIR = lf_dir

    from werkzeug.serving import make_server
    from src.dashboard.web import create_app

    app, socketio, _emit = create_app({"cors_allowed_origins": ["*"]})
    port = free_port()
    server = make_server("127.0.0.1", port, app, threaded=True)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    if not wait_http(base + "/health"):
        print("server did not come up", file=sys.stderr)
        return 1

    from playwright.sync_api import sync_playwright

    shots = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for name, width, height in (("desktop", 1440, 2000), ("mobile", 375, 1800)):
            page = browser.new_page(viewport={"width": width, "height": height})
            page.goto(base + "/", wait_until="domcontentloaded", timeout=30000)
            # wait for the research poll to populate LF panels — the first
            # research build is slow (cold TTL caches), allow a minute
            try:
                page.wait_for_selector(".lfm-card", timeout=60000)
            except Exception:  # noqa: BLE001
                print(f"warn: no .lfm-card in {name}", file=sys.stderr)
            page.wait_for_timeout(2500)
            path = outdir / f"{args.label}-{name}-{width}.png"
            page.screenshot(path=str(path), full_page=True)
            shots.append(str(path))
            # horizontal-scroll audit for mobile
            if width == 375:
                scrollw = page.evaluate("document.documentElement.scrollWidth")
                innerw = page.evaluate("window.innerWidth")
                print(f"mobile scrollWidth={scrollw} innerWidth={innerw} "
                      f"{'OVERFLOW' if scrollw > innerw else 'ok'}")
            page.close()
        browser.close()
    server.shutdown()
    server.server_close()
    print("\n".join(shots))
    return 0


if __name__ == "__main__":
    sys.exit(main())
