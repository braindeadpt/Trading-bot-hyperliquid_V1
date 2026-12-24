"""Liquidate.Fun recorder — Phase 2 continuous collection, zero trades.

Own process (scripts/research/liquidatefun_recorder.py), ``consumer="collect"``,
cadence per the frozen prereg Revisão 3 (§2/§7.5):

- ``/v1/snapshot`` every 10 min per coin (BTC/ETH/SOL) — 432 calls/day
- ``/v1/hl_orders`` every 15 min per coin — 288/day
- ``/v1/carry`` hourly per coin — 72/day
- ``/v1/health`` hourly — 24/day
- projected total 816/day <= the 850/day collect sub-cap

Storage contract (owner directive, Phase 2):
- own SQLite ``data/liquidatefun/recorder.db`` (WAL), one table per endpoint
  with ``ts_fetch_ms``, ``coin``, ``as_of``, ``age_s``, ``alerts_json``,
  ``ok``/``cause`` and the EXTRACTED fields M1–M3 need (never the whole raw
  payload every cycle — budget <= 20 MB/day).
- raw payload kept compressed (zlib) only as ONE schema sample per endpoint
  per UTC day in ``raw_samples``.
- failed/refused/stale cycles are rows too — ``ok=0`` with the cause
  (``not_decided`` semantics, prereg §7.6). Nothing is ever backfilled.
- feed freshness is evaluated with ``freshness.feed_freshness`` — each
  feed's own ``allow_s``, never the collection cadence.

The module is import-light (stdlib + the liquidatefun package) so it can run
inside the recorder container without the bot's heavy deps.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .client import LiquidateFunClient, LiquidateFunError
from .freshness import feed_freshness
from .retention import RetentionScheduler
from .agent_input import (
    canonical_json,
    extract_carry_agent_fragment,
    extract_hl_orders_agent_fragment,
    extract_snapshot_agent_fragment,
)
from .signals import (
    extract_hl_orders_fields,
    extract_snapshot_fields,
    s1_order_imbalance,
    s2_liquidation_imbalance,
    s3_funding_dispersion,
)

logger = logging.getLogger(__name__)

COINS: tuple = ("BTC", "ETH", "SOL")
SNAPSHOT_PERIOD_S = 600.0     # 10 min
HL_ORDERS_PERIOD_S = 900.0    # 15 min
CARRY_PERIOD_S = 3600.0       # 1 h
HEALTH_PERIOD_S = 3600.0      # 1 h
MIDS_PERIOD_S = 300.0         # 5 min — prereg §2: captured at every decision cycle
PROJECTED_CALLS_PER_DAY = 816  # §7.5 — must stay <= 850 collect cap
# allMids is a public Hyperliquid REST endpoint, NOT the Liquidate.Fun API:
# it never counts against PROJECTED_CALLS_PER_DAY / the LF budget.

DEFAULT_DB_PATH = Path("data/liquidatefun/recorder.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_fetch_ms INTEGER NOT NULL,
    coin TEXT NOT NULL,
    as_of TEXT,
    age_s REAL,
    ok INTEGER NOT NULL,
    cause TEXT,
    alerts_json TEXT,
    price_last REAL,
    long_liq_1h_usd REAL,
    short_liq_1h_usd REAL,
    oi_all_usd REAL,
    oi_hl_usd REAL,
    funding_pct REAL,
    accounts_long_pct REAL,
    depth_bid_usd REAL,
    depth_ask_usd REAL,
    agent_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_snapshot_coin_ts ON snapshot_cycles(coin, ts_fetch_ms);
CREATE TABLE IF NOT EXISTS hl_orders_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_fetch_ms INTEGER NOT NULL,
    coin TEXT NOT NULL,
    as_of TEXT,
    age_s REAL,
    ok INTEGER NOT NULL,
    cause TEXT,
    alerts_json TEXT,
    ref_price REAL,
    band_pct REAL,
    buy_triggers_usd REAL,
    sell_triggers_usd REAL,
    resting_bids_usd REAL,
    resting_asks_usd REAL,
    agent_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_hl_orders_coin_ts ON hl_orders_cycles(coin, ts_fetch_ms);
CREATE TABLE IF NOT EXISTS carry_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_fetch_ms INTEGER NOT NULL,
    coin TEXT NOT NULL,
    as_of TEXT,
    age_s REAL,
    ok INTEGER NOT NULL,
    cause TEXT,
    alerts_json TEXT,
    hl_rate_8h_pct REAL,
    median_others_8h_pct REAL,
    n_venues INTEGER,
    n_excluded INTEGER,
    excluded_json TEXT,
    agent_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_carry_coin_ts ON carry_cycles(coin, ts_fetch_ms);
CREATE TABLE IF NOT EXISTS health_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_fetch_ms INTEGER NOT NULL,
    coin TEXT NOT NULL DEFAULT '',
    as_of TEXT,
    age_s REAL,
    ok INTEGER NOT NULL,
    cause TEXT,
    alerts_json TEXT,
    n_feeds INTEGER,
    n_late INTEGER,
    worst_feed TEXT,
    worst_lag_s REAL,
    feeds_json TEXT,
    quota_used_today INTEGER,
    quota_per_day INTEGER,
    access_until TEXT
);
CREATE INDEX IF NOT EXISTS idx_health_ts ON health_cycles(ts_fetch_ms);
CREATE TABLE IF NOT EXISTS hl_mids (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_fetch_ms INTEGER NOT NULL,
    coin TEXT NOT NULL,
    mid REAL,
    ok INTEGER NOT NULL,
    cause TEXT
);
CREATE INDEX IF NOT EXISTS idx_hl_mids_coin_ts ON hl_mids(coin, ts_fetch_ms);
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    coin TEXT NOT NULL,
    source TEXT NOT NULL,
    s1 REAL,
    s2 REAL,
    s3 REAL,
    inputs_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_signals_coin_ts ON signals(coin, ts_ms);
CREATE TABLE IF NOT EXISTS raw_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    coin TEXT NOT NULL DEFAULT '',
    ts_fetch_ms INTEGER NOT NULL,
    payload_zlib BLOB NOT NULL,
    UNIQUE(day, endpoint, coin)
);
"""


def _ensure_agent_columns(con: sqlite3.Connection) -> None:
    """Additive migration for recorder DBs created before Phase 5."""
    for table in ("snapshot_cycles", "hl_orders_cycles", "carry_cycles"):
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if "agent_json" not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN agent_json TEXT")


def _utc_day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def _age_s(as_of_iso: Optional[str], now_ms: int) -> Optional[float]:
    """Seconds between the payload's as_of and the fetch — frescura real."""
    if not as_of_iso:
        return None
    try:
        text = as_of_iso.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, now_ms / 1000 - parsed.timestamp())
    except Exception:
        return None


class Recorder:
    """One collection process. All time injectable for tests."""

    def __init__(
        self,
        client: LiquidateFunClient,
        db_path: Path = DEFAULT_DB_PATH,
        coins: tuple = COINS,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        sleep_s: Callable[[float], None] = time.sleep,
        mids_fetcher: Optional[Callable[[], Dict[str, float]]] = None,
    ) -> None:
        self.client = client
        self.db_path = Path(db_path)
        self.coins = tuple(coins)
        self._now_ms = now_ms
        self._sleep = sleep_s
        # Injectable for tests; default is the real allMids POST. Never
        # touches the Liquidate.Fun budget — public HL endpoint.
        if mids_fetcher is None:
            from .hl_mids import fetch_all_mids
            mids_fetcher = fetch_all_mids
        self._mids_fetcher = mids_fetcher
        self._con: Optional[sqlite3.Connection] = None
        self._last_run: Dict[str, float] = {}
        # the data diet lives HERE and nowhere else — one place sweeps raw
        # samples / old steps, measures growth, vacuums (owner 2026-12-19)
        lf_dir = self.db_path.parent
        self.retention = RetentionScheduler(
            self.db_path, lf_dir, lf_dir / "m5" / "m5.db",
            now_ms=self._now_ms, m6_db=lf_dir / "m6" / "m6.db")

    # -- db -------------------------------------------------------------------

    def connect(self) -> sqlite3.Connection:
        if self._con is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._con = sqlite3.connect(str(self.db_path), timeout=10.0)
            self._con.row_factory = sqlite3.Row
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA synchronous=NORMAL")
            self._con.executescript(_SCHEMA)
            _ensure_agent_columns(self._con)
            self._con.commit()
        return self._con

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    # -- row writers ------------------------------------------------------------

    def _insert(self, table: str, row: Dict[str, Any]) -> None:
        con = self.connect()
        cols = ", ".join(row)
        con.execute(
            f"INSERT INTO {table} ({cols}) VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()))
        con.commit()

    def _maybe_raw_sample(self, endpoint: str, coin: str,
                          payload: Dict[str, Any], ts_ms: int) -> None:
        """One compressed schema sample per endpoint+coin per UTC day —
        the 20 MB/day budget forbids keeping every raw payload."""
        day = _utc_day(ts_ms)
        blob = zlib.compress(json.dumps(payload, default=str).encode("utf-8"))
        try:
            self.connect().execute(
                "INSERT OR IGNORE INTO raw_samples"
                " (day, endpoint, coin, ts_fetch_ms, payload_zlib)"
                " VALUES (?,?,?,?,?)",
                (day, endpoint, coin, ts_ms, blob))
            self.connect().commit()
        except Exception as exc:  # noqa: BLE001 — sample loss must not kill collection
            logger.warning("raw sample write failed (%s)", type(exc).__name__)

    def _base_row(self, coin: str, resp: Any, ts_ms: int,
                  ok: bool, cause: Optional[str]) -> Dict[str, Any]:
        as_of = resp.as_of.isoformat() if resp is not None else None
        alerts = resp.alerts if resp is not None else []
        return {
            "ts_fetch_ms": ts_ms, "coin": coin, "as_of": as_of,
            "age_s": _age_s(as_of, ts_ms),
            "ok": 1 if ok else 0, "cause": cause,
            "alerts_json": json.dumps(alerts, default=str),
        }

    # -- endpoint cycles -----------------------------------------------------------

    def fetch_snapshot(self, coin: str) -> Dict[str, Any]:
        ts_ms = self._now_ms()
        try:
            resp = self.client.snapshot(coin)
        except LiquidateFunError as exc:
            cause = getattr(exc, "cause", None) or type(exc).__name__
            row = self._base_row(coin, None, ts_ms, ok=False, cause=cause)
            self._insert("snapshot_cycles", {**row, **{k: None for k in (
                "price_last", "long_liq_1h_usd", "short_liq_1h_usd", "oi_all_usd",
                "oi_hl_usd", "funding_pct", "accounts_long_pct", "depth_bid_usd",
                "depth_ask_usd", "agent_json")}})
            logger.warning("snapshot %s not_decided: %s", coin, cause)
            return row
        fields = extract_snapshot_fields(resp.payload)
        cause = None
        if resp.alerts:
            cause = "meta_alerts"
        missing = [k for k in ("long_liq_1h_usd", "short_liq_1h_usd",
                               "oi_all_usd", "oi_hl_usd") if fields[k] is None]
        if missing:
            cause = (cause + "+" if cause else "") + "missing_fields"
        row = self._base_row(coin, resp, ts_ms, ok=cause is None, cause=cause)
        fields["agent_json"] = canonical_json(extract_snapshot_agent_fragment(resp.payload))
        self._insert("snapshot_cycles", {**row, **fields})
        self._maybe_raw_sample("snapshot", coin, resp.payload, ts_ms)
        self._record_signal(coin, ts_ms, "snapshot",
                            s2=s2_liquidation_imbalance(
                                fields["long_liq_1h_usd"], fields["short_liq_1h_usd"],
                                fields["oi_all_usd"]),
                            inputs={"oi_hl_usd": fields["oi_hl_usd"]})
        return row

    def fetch_hl_orders(self, coin: str) -> Dict[str, Any]:
        ts_ms = self._now_ms()
        try:
            resp = self.client.hl_orders(coin, pct_band=1.0)
        except LiquidateFunError as exc:
            cause = getattr(exc, "cause", None) or type(exc).__name__
            row = self._base_row(coin, None, ts_ms, ok=False, cause=cause)
            self._insert("hl_orders_cycles", {**row, **{k: None for k in (
                "ref_price", "band_pct", "buy_triggers_usd", "sell_triggers_usd",
                "resting_bids_usd", "resting_asks_usd", "agent_json")}})
            logger.warning("hl_orders %s not_decided: %s", coin, cause)
            return row
        fields = extract_hl_orders_fields(resp.payload)
        cause = None
        if resp.alerts:
            cause = "meta_alerts"
        if fields["buy_triggers_usd"] is None or fields["sell_triggers_usd"] is None:
            cause = (cause + "+" if cause else "") + "missing_fields"
        row = self._base_row(coin, resp, ts_ms, ok=cause is None, cause=cause)
        fields["agent_json"] = canonical_json(extract_hl_orders_agent_fragment(resp.payload))
        self._insert("hl_orders_cycles", {**row, **fields})
        self._maybe_raw_sample("hl_orders", coin, resp.payload, ts_ms)
        oi_hl = self._latest_oi_hl(coin, ts_ms)
        self._record_signal(coin, ts_ms, "hl_orders",
                            s1=s1_order_imbalance(
                                fields["buy_triggers_usd"], fields["sell_triggers_usd"],
                                oi_hl),
                            inputs={"oi_hl_usd": oi_hl,
                                    "oi_source": "latest snapshot <= ts"})
        return row

    def fetch_carry(self, coin: str) -> Dict[str, Any]:
        ts_ms = self._now_ms()
        try:
            resp = self.client.carry(coin)
        except LiquidateFunError as exc:
            cause = getattr(exc, "cause", None) or type(exc).__name__
            row = self._base_row(coin, None, ts_ms, ok=False, cause=cause)
            self._insert("carry_cycles", {**row, **{k: None for k in (
                "hl_rate_8h_pct", "median_others_8h_pct", "n_venues",
                "n_excluded", "excluded_json", "agent_json")}})
            logger.warning("carry %s not_decided: %s", coin, cause)
            return row
        s3 = s3_funding_dispersion(resp.payload.get("exchanges"))
        cause = None
        if resp.alerts:
            cause = "meta_alerts"
        if s3.value is None:
            cause = (cause + "+" if cause else "") + "missing_fields"
        row = self._base_row(coin, resp, ts_ms, ok=cause is None, cause=cause)
        row.update({
            "hl_rate_8h_pct": s3.hl_rate_8h_pct,
            "median_others_8h_pct": s3.median_others_8h_pct,
            "n_venues": s3.n_venues,
            "n_excluded": len(s3.excluded),
            "excluded_json": json.dumps(list(s3.excluded)),
        })
        row["agent_json"] = canonical_json(extract_carry_agent_fragment(resp.payload))
        self._insert("carry_cycles", row)
        self._maybe_raw_sample("carry", coin, resp.payload, ts_ms)
        self._record_signal(coin, ts_ms, "carry", s3=s3.value,
                            inputs={"n_in_median": s3.n_in_median,
                                    "excluded": list(s3.excluded)})
        return row

    def fetch_health(self) -> Dict[str, Any]:
        ts_ms = self._now_ms()
        try:
            resp = self.client.health()
        except LiquidateFunError as exc:
            cause = getattr(exc, "cause", None) or type(exc).__name__
            row = self._base_row("", None, ts_ms, ok=False, cause=cause)
            self._insert("health_cycles", {**row, **{k: None for k in (
                "n_feeds", "n_late", "worst_feed", "worst_lag_s", "feeds_json",
                "quota_used_today", "quota_per_day", "access_until")}})
            logger.warning("health not_decided: %s", cause)
            return row
        states = feed_freshness(resp.payload)
        late = {n: s for n, s in states.items() if not s["ok"]}
        worst = max((s for s in states.items() if s[1]["age_s"] is not None),
                    key=lambda kv: kv[1]["age_s"], default=(None, None))
        you = resp.payload.get("you") if isinstance(resp.payload.get("you"), dict) else {}
        cause = "meta_alerts" if resp.alerts else None
        row = self._base_row("", resp, ts_ms, ok=cause is None, cause=cause)
        row.update({
            "n_feeds": len(states),
            "n_late": len(late),
            "worst_feed": worst[0],
            "worst_lag_s": worst[1]["age_s"] if worst[1] else None,
            "feeds_json": json.dumps(states, default=str),
            "quota_used_today": you.get("used_today"),
            "quota_per_day": you.get("per_day"),
            "access_until": you.get("access_until"),
        })
        self._insert("health_cycles", row)
        self._maybe_raw_sample("health", "", resp.payload, ts_ms)
        return row

    def fetch_mids(self) -> List[Dict[str, Any]]:
        """One allMids capture covering every experiment coin — 5-min
        cadence aligned to the wall clock (prereg §2). One HTTP call, one
        row per coin; missing coins are degraded rows (ok=0), never zero.
        Public HL endpoint — does not count against the LF budget."""
        ts_ms = self._now_ms()
        try:
            mids = self._mids_fetcher()
        except Exception as exc:
            cause = type(exc).__name__
            rows = []
            for coin in self.coins:
                row = {"ts_fetch_ms": ts_ms, "coin": coin, "mid": None,
                       "ok": 0, "cause": cause}
                self._insert("hl_mids", row)
                rows.append(row)
            logger.warning("hl_mids not_decided: %s", cause)
            return rows
        rows = []
        for coin in self.coins:
            mid = mids.get(coin)
            row = {"ts_fetch_ms": ts_ms, "coin": coin,
                   "mid": float(mid) if mid is not None else None,
                   "ok": 1 if mid is not None else 0,
                   "cause": None if mid is not None else "missing_coin"}
            self._insert("hl_mids", row)
            rows.append(row)
        return rows

    # -- signals ------------------------------------------------------------------

    def _latest_oi_hl(self, coin: str, ts_ms: int) -> Optional[float]:
        """Freshest successful HL OI at or before ts — never forward."""
        try:
            row = self.connect().execute(
                "SELECT oi_hl_usd FROM snapshot_cycles"
                " WHERE coin=? AND ts_fetch_ms<=? AND oi_hl_usd IS NOT NULL"
                " ORDER BY ts_fetch_ms DESC LIMIT 1", (coin, ts_ms)).fetchone()
            return float(row["oi_hl_usd"]) if row else None
        except Exception:  # noqa: BLE001
            return None

    def _record_signal(self, coin: str, ts_ms: int, source: str,
                       s1: Optional[float] = None, s2: Optional[float] = None,
                       s3: Optional[float] = None,
                       inputs: Optional[Dict[str, Any]] = None) -> None:
        if s1 is None and s2 is None and s3 is None:
            return  # degraded cycle — no invented signal row
        self._insert("signals", {
            "ts_ms": ts_ms, "coin": coin, "source": source,
            "s1": s1, "s2": s2, "s3": s3,
            "inputs_json": json.dumps(inputs or {}, default=str)})

    # -- scheduling -----------------------------------------------------------------

    def due_jobs(self, now_s: float, last_run: Dict[str, float]) -> List[tuple]:
        """Which (endpoint, coin) jobs are due at *now_s* given their last
        run times. Cadence alignment is to the wall clock (period boundaries),
        so a restart does not shift the grid."""
        jobs: List[tuple] = []
        def due(key: str, period: float) -> bool:
            if int(now_s // period) != int(last_run.get(key, -period * 2) // period):
                return True
            return False
        for coin in self.coins:
            if due(f"snapshot:{coin}", SNAPSHOT_PERIOD_S):
                jobs.append(("snapshot", coin))
            if due(f"hl_orders:{coin}", HL_ORDERS_PERIOD_S):
                jobs.append(("hl_orders", coin))
            if due(f"carry:{coin}", CARRY_PERIOD_S):
                jobs.append(("carry", coin))
        if due("health:", HEALTH_PERIOD_S):
            jobs.append(("health", ""))
        if due("mids:", MIDS_PERIOD_S):
            jobs.append(("mids", ""))  # one call covers all coins
        return jobs

    def run_once(self) -> int:
        """Run every due job once. Returns the number of jobs executed —
        the testable unit of the daemon loop."""
        now_s = self._now_ms() / 1000
        jobs = self.due_jobs(now_s, self._last_run)
        for endpoint, coin in jobs:
            key = f"{endpoint}:{coin}"
            try:
                if endpoint == "snapshot":
                    self.fetch_snapshot(coin)
                elif endpoint == "hl_orders":
                    self.fetch_hl_orders(coin)
                elif endpoint == "carry":
                    self.fetch_carry(coin)
                elif endpoint == "mids":
                    self.fetch_mids()
                else:
                    self.fetch_health()
            except Exception as exc:  # noqa: BLE001 — one bad cycle must never kill collection
                logger.error("%s %s cycle crashed: %s: %s",
                             endpoint, coin, type(exc).__name__, exc)
            self._last_run[key] = now_s
        return len(jobs)

    def run_forever(self, stop_flag: Optional[Callable[[], bool]] = None) -> None:
        """Daemon loop — wakes each half-minute, runs whatever is due."""
        self._last_run = {}
        logger.info("liquidatefun recorder starting — coins=%s db=%s",
                    ",".join(self.coins), self.db_path)
        while not (stop_flag and stop_flag()):
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001
                logger.error("run_once crashed: %s: %s", type(exc).__name__, exc)
            try:
                self.retention.maybe_measure()
                self.retention.maybe_run_daily()
            except Exception as exc:  # noqa: BLE001 — the diet never kills collection
                logger.error("retention hooks crashed: %s: %s", type(exc).__name__, exc)
            self._sleep(30.0)
