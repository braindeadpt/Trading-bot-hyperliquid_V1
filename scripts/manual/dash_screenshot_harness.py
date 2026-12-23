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


def seed_recorder_cycles_healthy(lf_dir: Path) -> None:
    """Fresh rows in every endpoint table — recolha reads «running», so the
    fixture dashboard shows a healthy collection state (no banner noise)."""
    now = _now_ms()
    rec = sqlite3.connect(str(lf_dir / "recorder.db"))
    cols = ("ts_fetch_ms INTEGER, coin TEXT, as_of TEXT, age_s REAL,"
            " alerts_json TEXT, ok INTEGER, cause TEXT")
    for table, age in (("snapshot_cycles", 120.0), ("hl_orders_cycles", 300.0),
                       ("carry_cycles", 600.0), ("health_cycles", 600.0)):
        rec.execute(
            f"CREATE TABLE IF NOT EXISTS {table} (id INTEGER PRIMARY KEY, {cols})")
        rec.execute(
            f"INSERT INTO {table} (ts_fetch_ms,coin,as_of,age_s,alerts_json,ok,cause)"
            " VALUES (?,?,?,?,NULL,1,NULL)",
            (now - 2 * MINUTE_MS, "BTC", "2026-12-23T13:00:00Z", age))
    try:
        rec.execute("ALTER TABLE health_cycles ADD COLUMN access_until TEXT")
    except sqlite3.OperationalError:
        pass
    rec.execute("UPDATE health_cycles SET access_until='2027-06-01'")
    rec.commit()
    rec.close()


def build_fixture_research_dir(base: Path) -> Path:
    """Synthetic shadow-ledger dir — CarryA1, UnlockShort, Boros and ResMom
    with open positions AND closed trades, so the positions table, the feed
    and the strategy cards all have honest fixture data."""
    res = base / "research"
    res.mkdir(parents=True, exist_ok=True)
    now = _now_ms()
    midnight = _utc_midnight_ms(now)

    # ── CarryA1 — one open episode + two closed + fresh heartbeat ──
    from src.research.carry_shadow.ledger import _SCHEMA as CARRY_SCHEMA
    con = sqlite3.connect(str(res / "carry_shadow.db"))
    con.row_factory = sqlite3.Row
    con.executescript(CARRY_SCHEMA)
    con.execute(
        "INSERT INTO episodes (pair,perp,state,entry_decision_ms,opened_ms,"
        " p0,s0,q,margin,cum_f,realized_pnl,cost_bps)"
        " VALUES ('BTC','BTCUSDT','open',?,?,87100.0,86850.0,1.0,0.6,4.25,1.10,3.0)",
        (now - 5 * 3_600_000, now - 5 * 3_600_000))
    for i, pnl in enumerate((6.2, -2.1)):
        con.execute(
            "INSERT INTO episodes (pair,perp,state,entry_decision_ms,opened_ms,"
            " closed_ms,close_reason,p0,s0,q,margin,cum_f,realized_pnl,cost_bps)"
            " VALUES ('ETH','ETHUSDT','closed',?,?,?,?,61000.0,60500.0,1.0,0.6,?,?,3.0)",
            (now - (3 - i) * DAY_MS, now - (3 - i) * DAY_MS,
             now - (2 - i) * DAY_MS, "funding_exit" if i == 0 else "delev_floor",
             0.8, pnl))
    # the card's liveness heartbeat is the events stream — episodes stay
    # open for days, so a fresh funding/mark event is what reads «running»
    con.execute(
        "INSERT INTO events (ts_ms,episode_id,kind,data) VALUES (?,1,'funding','{}')",
        (now - 20 * MINUTE_MS,))
    con.execute(
        "INSERT INTO events (ts_ms,episode_id,kind,data) VALUES (?,1,'fill','{}')",
        (now - 5 * 3_600_000,))
    con.commit()
    con.close()

    # ── UnlockShort — one open sim + one closed ──
    from src.research.unlock_shadow.ledger import _SCHEMA as UNLOCK_SCHEMA
    con = sqlite3.connect(str(res / "unlock_shadow.db"))
    con.row_factory = sqlite3.Row
    con.executescript(UNLOCK_SCHEMA)
    con.execute(
        "INSERT INTO unlock_sims (kind,token,state,hedge_notional_usd,"
        " tok_px_in,btc_px_in,beta,window_start_ms,window_end_ms)"
        " VALUES ('event','HYPE','open',2500.0,22.5,61000.0,1.4,?,?)",
        (now - 3 * 3_600_000, now + 5 * DAY_MS))
    con.execute(
        "INSERT INTO unlock_sims (kind,token,state,hedge_notional_usd,"
        " tok_px_in,tok_px_out,btc_px_in,beta,window_start_ms,window_end_ms,"
        " gross_usd,fees_usd,net_usd,net_bps,priced_in_ms,priced_out_ms)"
        " VALUES ('event','ARB','closed',2500.0,0.82,0.71,61000.0,1.1,?,?,"
        " 130.0,12.0,118.0,118.0,?,?)",
        (now - 8 * DAY_MS, now - 4 * DAY_MS, now - 6 * DAY_MS, now - 4 * DAY_MS))
    # heartbeat — the card's liveness is the daily snapshot writer, not
    # event closes (monthly)
    con.execute(
        "INSERT INTO unlock_snapshots (ts_ms,source,token,sha256,payload_json,n_raw)"
        " VALUES (?,'defillama','HYPE','deadbeef','{}',3)",
        (now - 2 * 3_600_000,))
    con.commit()
    con.close()

    # ── Boros — one open trade with marks + one closed ──
    from src.boros_shadow.ledger import _SCHEMA as BOROS_SCHEMA
    con = sqlite3.connect(str(res / "boros_shadow.db"))
    con.row_factory = sqlite3.Row
    con.executescript(BOROS_SCHEMA)
    cur = con.execute(
        "INSERT INTO boros_trades (asset,venue_b,maturity_ms,structure,direction,"
        " state,entry_ms,capital_usd,fixed_bruto,net_apy)"
        " VALUES ('ETH','hyperliquid',?,'perp','long','open',?,2000.0,0.082,0.071)",
        (now + 30 * DAY_MS, now - 26 * 3_600_000))
    open_id = int(cur.lastrowid)
    for mi in range(7):
        # hourly-ish marks ending 30 min ago — the card reads staleness off
        # the freshest mark (90 min budget)
        con.execute(
            "INSERT INTO boros_marks (trade_id,ts_ms,on_schedule,legs_json,yu_json,"
            " equity_pooled,funding_usd) VALUES (?,?,1,'[]','{}',?,?)",
            (open_id, now - (6 - mi) * 4 * 3_600_000 - (30 * MINUTE_MS if mi == 6 else 0),
             2000.0 + mi * 2.0, mi * 0.5))
    cur = con.execute(
        "INSERT INTO boros_trades (asset,venue_b,maturity_ms,structure,direction,"
        " state,entry_ms,capital_usd,fixed_bruto,net_apy)"
        " VALUES ('BTC','hyperliquid',?,'perp','long','closed',?,2000.0,0.075,0.066)",
        (now - 10 * DAY_MS, now - 20 * DAY_MS))
    close_trade_id = int(cur.lastrowid)
    try:
        con.execute(
            "INSERT INTO boros_close (trade_id,ts_ms,reason,fixed_usd,floating_usd,"
            " basis_usd,costs_usd,realized_usd,realized_apy_cap)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (close_trade_id, now - 10 * DAY_MS, "matured", 40.0, 5.0, 3.0, 2.0, 36.0, 0.06))
    except sqlite3.OperationalError:
        pass  # boros_close shape drift — feed degrades, positions unaffected
    con.commit()
    con.close()

    # ── ResMom — arm A open basket (10 legs) + closed legs, BIN reference ──
    from src.resmom_shadow.ledger import _SCHEMA as RESMOM_SCHEMA
    con = sqlite3.connect(str(res / "resmom_shadow.db"))
    con.row_factory = sqlite3.Row
    con.executescript(RESMOM_SCHEMA)
    syms = ["DOGE", "AVAX", "LINK", "NEAR", "ARB", "OP", "INJ", "TIA", "SEI", "SUI"]
    px = {"DOGE": 0.31, "AVAX": 28.0, "LINK": 14.5, "NEAR": 4.2, "ARB": 0.75,
          "OP": 1.85, "INJ": 19.0, "TIA": 4.8, "SEI": 0.42, "SUI": 3.1}
    for i, sym in enumerate(syms):
        con.execute(
            "INSERT INTO resmom_positions (rebalance_id,arm,symbol,side,weight,"
            " qty,entry_px,entry_ms,funding_usd,status)"
            " VALUES (2,'A',?,?,?,?,?,?,0.0,'open')",
            (sym, "long" if i % 2 == 0 else "short", 0.1,
             1000.0 / px[sym], px[sym], now - (20 + i) * 3_600_000))
    for i, sym in enumerate(syms[:3]):
        con.execute(
            "INSERT INTO resmom_positions (rebalance_id,arm,symbol,side,weight,"
            " qty,entry_px,entry_ms,funding_usd,status)"
            " VALUES (2,'BIN',?,?,?,?,?,?,0.0,'open')",
            (sym + "USDT", "long", 0.1, 500.0 / px[sym], px[sym], now - 30 * 3_600_000))
    # closed legs from the previous weekly batch — feed rows
    for i, sym in enumerate(syms):
        pnl = round((i - 4.5) * 3.2, 2)
        con.execute(
            "INSERT INTO resmom_positions (rebalance_id,arm,symbol,side,weight,"
            " qty,entry_px,exit_px,entry_ms,exit_ms,status,funding_usd,pnl_usd,"
            " close_reason) VALUES (1,'A',?,?,?,?,?,?,?,?,'closed',0.3,?,?)",
            (sym, "long" if i % 2 == 0 else "short", 0.1, 1000.0 / px[sym],
             px[sym], px[sym] * 1.01, now - 9 * DAY_MS, now - 2 * DAY_MS,
             pnl, "rebalance"))
    # nav series — card equity + dd — daily rows with the freshest inside
    # the 30 h staleness budget
    nav = 10_000.0
    for wi in range(4):
        nav += 35.0 * (1 if wi % 2 == 0 else -0.6)
        for arm in ("A", "B", "BIN"):
            con.execute(
                "INSERT INTO resmom_nav (ts_ms,arm,nav_usd,gross_usd,n_positions,dd_pct)"
                " VALUES (?,?,?,?,10,?)",
                (now - (4 - wi) * 7 * DAY_MS, arm, round(nav, 2), 10_000.0, -1.2))
    for arm in ("A", "B", "BIN"):
        con.execute(
            "INSERT INTO resmom_nav (ts_ms,arm,nav_usd,gross_usd,n_positions,dd_pct)"
            " VALUES (?,?,?,?,10,?)",
            (now - 6 * 3_600_000, arm, round(nav + 12.0, 2), 10_000.0, -0.8))
    # funding cashflow on the open basket — the aggregate row sums it
    con.execute(
        "UPDATE resmom_positions SET funding_usd = 0.42"
        " WHERE status='open' AND arm='A'")
    con.execute(
        "UPDATE resmom_positions SET funding_usd = -0.11"
        " WHERE status='open' AND arm='BIN'")
    # daemon heartbeat meta — the card prefers it over nav freshness
    con.execute(
        "INSERT INTO resmom_meta (k,v,ts_ms) VALUES ('hb_ts_ms',?,?)",
        (str(now - 10 * MINUTE_MS), now - 10 * MINUTE_MS))
    con.commit()
    con.close()
    return res


def build_fixture_live_dir(base: Path) -> Path:
    """Synthetic data/live — JevJudge bot.db with one open trade (draining
    the KILLED experiment) plus closed history, and ivgate's fresh
    scoreboard in the research hyperliquid.db. Keeps every strategy card
    out of the error state without touching the real data dir."""
    live = base / "live"
    live.mkdir(parents=True, exist_ok=True)
    now = _now_ms()
    con = sqlite3.connect(str(live / "bot.db"))
    con.row_factory = sqlite3.Row
    con.execute(
        "CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " strategy TEXT, symbol TEXT, side TEXT, size REAL, entry_price REAL,"
        " exit_price REAL, pnl_usd REAL, pnl_pct REAL, entry_fee REAL,"
        " funding_paid REAL, signal_metadata TEXT, status TEXT,"
        " entry_time INTEGER, exit_time INTEGER, exit_reason TEXT)")
    con.execute(
        "CREATE TABLE candles_1m (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " symbol TEXT, timestamp_ms INTEGER, open REAL, high REAL, low REAL,"
        " close REAL, volume REAL)")
    # one open paper row — the card reads «drenando posições abertas», the
    # state a KILLED experiment with open rows honestly has
    con.execute(
        "INSERT INTO trades (strategy,symbol,side,size,entry_price,status,entry_time)"
        " VALUES ('JevJudge','SOL','long',4.0,124.80,'open',?)",
        (now - 7 * 3_600_000,))
    for i, pnl in enumerate((3.4, -1.8, 2.6, -0.9, 4.1)):
        entry = now - (10 - i) * DAY_MS
        con.execute(
            "INSERT INTO trades (strategy,symbol,side,size,entry_price,exit_price,"
            " pnl_usd,pnl_pct,entry_fee,funding_paid,signal_metadata,status,"
            " entry_time,exit_time,exit_reason)"
            " VALUES ('JevJudge','ETH',?,?,?,?,?,?,?,0.0,'{}','closed',?,?,'tp')",
            ("long" if i % 2 == 0 else "short", 2.0, 2400.0 + i * 10,
             2405.0 + i * 10, pnl, round(pnl / 4800 * 100, 2), 0.4,
             entry, entry + 6 * 3_600_000))
    con.execute(
        "INSERT INTO candles_1m (symbol,timestamp_ms,open,high,low,close,volume)"
        " VALUES ('SOL',?,126.0,126.4,125.8,126.20,1000)",
        (now - MINUTE_MS,))
    con.execute(
        "INSERT INTO candles_1m (symbol,timestamp_ms,open,high,low,close,volume)"
        " VALUES ('ETH',?,2420.0,2422.0,2418.0,2421.0,800)",
        (now - MINUTE_MS,))
    con.commit()
    con.close()

    # ivgate — fresh confirmation board in the research hyperliquid.db
    import json as _json
    res = base / "research"
    res.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(res / "hyperliquid.db"))
    con.execute(
        "CREATE TABLE shadow_outcome_scoreboards (id INTEGER PRIMARY KEY"
        " AUTOINCREMENT, evaluated_at_ms INTEGER, metrics_json TEXT)")
    board = {
        "strategy": "VWAPDeviation", "variant": "iv_gate",
        "sealed": False, "n_independent": 12, "n_evaluated": 18,
        "confirmation_min_indep": 30,
        "net_hypothetical_pnl_pct": 1.84, "win_rate": 0.55,
        "evaluated_ms": now - 3 * 3_600_000, "batch_ms": now - 3 * 3_600_000,
    }
    con.execute(
        "INSERT INTO shadow_outcome_scoreboards (evaluated_at_ms,metrics_json)"
        " VALUES (?,?)", (now - 3 * 3_600_000, _json.dumps(board)))
    con.commit()
    con.close()
    return live


def make_fake_engine(now: int):
    """Stub engine exposing exactly what the dashboard reads — portfolio KPI
    metrics and one open position. Capital is the owner's audit example so
    the unsigned-balance format is visible in the captures."""
    class _Pos:
        def __init__(self, entry_price, size, side, entry_ms):
            self.entry_price = entry_price
            self.size = size
            self.side = side
            self.current_price = entry_price
            self.entry_time_ms = entry_ms
            self.metadata = {"strategy": "JevJudge"}

    class _Portfolio:
        def build_live_dashboard_metrics(self, _marks):
            return {
                "capital": 18_864.03,
                "daily_pnl": 41.20, "daily_pnl_pct": 0.22,
                "daily_equity_pnl": 41.20,
                "daily_unrealized_pnl": -12.50,
                "daily_realized_pnl": 53.70,
                "day_start_equity": 18_822.83,
                "max_drawdown_pct": 1.85, "daily_max_drawdown_pct": 0.4,
                "open_positions": 1, "daily_trades": 3, "total_trades": 212,
                "timestamp_ms": now, "unrealized_pnl": -12.50,
            }

        def get_positions_sync(self):
            return {"ETH": _Pos(2_940.0, 0.5, "long", now - 45 * MINUTE_MS)}

    class _Engine:
        portfolio = _Portfolio()
        _latest_price: dict = {}
        _last_market_events: dict = {}
        _config = {"mode": "paper"}
        _running = True
        uptime_sec = 3_600

        def get_mark_prices_sync(self):
            return {"ETH": 2_915.0}

    return _Engine()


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
    seed_recorder_cycles_healthy(lf_dir)
    research_dir = build_fixture_research_dir(tmp)
    live_dir = build_fixture_live_dir(tmp)

    # monkeypatch the data dirs before any builder runs
    import src.research.paper_trades as pt
    pt._LF_DIR = lf_dir
    pt._RESEARCH = research_dir
    pt._LIVE = live_dir

    from werkzeug.serving import make_server
    import src.dashboard.web as webmod
    from src.dashboard.web import create_app

    # fixture motor — the KPI block and the positions table read the engine
    webmod._engine = make_fake_engine(_now_ms())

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
