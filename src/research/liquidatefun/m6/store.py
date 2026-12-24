"""M6 SQLite store — minute metrics, event evidence, decision archive.

Only compact derived metrics are stored. Raw L2 books never persist. Decision
input packages are zlib-compressed and are later slimmed by retention; hashes,
actions, reasons and costs are permanent evidence.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..agent_input import canonical_json, sha256_text

MINUTE_MS = 60_000
HOUR_MS = 3_600_000
DETECTOR_LOOKBACK_MS = 24 * HOUR_MS
DETECTOR_MIN_HISTORY_MS = 6 * HOUR_MS
EVENT_COOLDOWN_MS = 5 * MINUTE_MS
MAX_EVENT_CALLS_PER_DAY = 96
DAILY_COST_CAP_USD = 0.50

METRIC_COLUMNS = (
    "mid", "spread_bps",
    "bid_depth_10bp_usd", "ask_depth_10bp_usd",
    "bid_depth_25bp_usd", "ask_depth_25bp_usd",
    "bid_depth_50bp_usd", "ask_depth_50bp_usd",
    "imbalance_25bp", "book_imbalance_25bp_abs",
    "oi", "funding", "candle_close", "candle_volume",
    "liq_long_5m_usd", "liq_short_5m_usd",
    "price_abs_chg_1m_pct", "price_abs_chg_5m_pct",
    "volume_5m", "liquidations_5m_usd", "oi_abs_chg_5m_pct",
    "book_age_ms", "meta_age_ms", "candle_age_ms", "liquidation_age_ms",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lf_m6_metrics_minute (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    coin TEXT NOT NULL,
    mid REAL,
    spread_bps REAL,
    bid_depth_10bp_usd REAL,
    ask_depth_10bp_usd REAL,
    bid_depth_25bp_usd REAL,
    ask_depth_25bp_usd REAL,
    bid_depth_50bp_usd REAL,
    ask_depth_50bp_usd REAL,
    imbalance_25bp REAL,
    book_imbalance_25bp_abs REAL,
    oi REAL,
    funding REAL,
    candle_close REAL,
    candle_volume REAL,
    liq_long_5m_usd REAL,
    liq_short_5m_usd REAL,
    price_abs_chg_1m_pct REAL,
    price_abs_chg_5m_pct REAL,
    volume_5m REAL,
    liquidations_5m_usd REAL,
    oi_abs_chg_5m_pct REAL,
    book_age_ms INTEGER,
    meta_age_ms INTEGER,
    candle_age_ms INTEGER,
    liquidation_age_ms INTEGER,
    data_json TEXT NOT NULL DEFAULT '{}',
    created_ts_ms INTEGER NOT NULL,
    UNIQUE(ts_ms, coin)
);
CREATE INDEX IF NOT EXISTS idx_m6_metrics_coin_ts
    ON lf_m6_metrics_minute(coin, ts_ms);

CREATE TABLE IF NOT EXISTS lf_m6_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    coin TEXT NOT NULL,
    cause TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    percentiles_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,
    status_detail TEXT,
    decision_id INTEGER,
    created_ts_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_m6_events_coin_ts
    ON lf_m6_events(coin, ts_ms);

CREATE TABLE IF NOT EXISTS lf_m6_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    kind TEXT NOT NULL,
    decision_key TEXT NOT NULL UNIQUE,
    day TEXT NOT NULL,
    event_id INTEGER,
    agent_version TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    input_zlib BLOB,
    input_uncompressed_bytes INTEGER NOT NULL DEFAULT 0,
    prompt_sha256 TEXT NOT NULL,
    model TEXT NOT NULL,
    params_json TEXT NOT NULL,
    raw_response_json TEXT,
    reasoning TEXT,
    tokens_in INTEGER,
    tokens_out INTEGER,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms INTEGER,
    final_actions_json TEXT NOT NULL,
    decision_status TEXT NOT NULL,
    cause TEXT,
    data_ts_ms INTEGER,
    execution_json TEXT,
    empty_retry INTEGER NOT NULL DEFAULT 0,
    call_attempted INTEGER NOT NULL DEFAULT 0,
    created_ts_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_m6_decisions_ts ON lf_m6_decisions(ts_ms);
CREATE INDEX IF NOT EXISTS idx_m6_decisions_day_kind ON lf_m6_decisions(day, kind);

CREATE TABLE IF NOT EXISTS lf_m6_memory (
    coin TEXT PRIMARY KEY,
    watching_for TEXT,
    invalidation TEXT,
    updated_ts_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS lf_m6_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lf_m6_hl_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    endpoint TEXT NOT NULL,
    coin TEXT,
    status TEXT NOT NULL,
    bytes INTEGER NOT NULL DEFAULT 0,
    weight REAL NOT NULL DEFAULT 0.0,
    latency_ms INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_m6_hl_requests_ts ON lf_m6_hl_requests(ts_ms);

-- M6 v2 (owner decision 2026-12-23): compact extracts of the five LF
-- context sources. Only the extract persists — never the raw response.
CREATE TABLE IF NOT EXISTS lf_m6_lf_context (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    source TEXT NOT NULL,
    coin TEXT,
    as_of TEXT,
    payload_json TEXT NOT NULL,
    created_ts_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_m6_lf_context_source_ts
    ON lf_m6_lf_context(source, coin, ts_ms);
"""


def utc_day(ts_ms: int) -> str:
    return datetime.fromtimestamp(int(ts_ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def nearest_rank(values: List[float], pct: float) -> Optional[float]:
    vals = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)))
    if not vals:
        return None
    rank = max(1, int(math.ceil(pct / 100.0 * len(vals))))
    return vals[min(rank, len(vals)) - 1]


class M6Store:
    """Small typed access layer for ``data/liquidatefun/m6/m6.db``."""

    def __init__(self, db_path: Path,
                 now_ms=lambda: int(time.time() * 1000)) -> None:
        self.db_path = Path(db_path)
        self._now_ms = now_ms
        self._con: Optional[sqlite3.Connection] = None

    def connect(self) -> sqlite3.Connection:
        if self._con is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._con = sqlite3.connect(str(self.db_path), timeout=10.0)
            self._con.row_factory = sqlite3.Row
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA synchronous=NORMAL")
            self._con.executescript(_SCHEMA)
            self._con.commit()
        return self._con

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    # -- minute metrics ------------------------------------------------------

    def insert_metric(self, ts_ms: int, coin: str, **fields: Any) -> None:
        data = {k: fields.pop(k) for k in list(fields.keys()) if k not in METRIC_COLUMNS}
        cols = ["ts_ms", "coin"]
        vals: List[Any] = [int(ts_ms), coin]
        for col in METRIC_COLUMNS:
            if col in fields:
                cols.append(col)
                vals.append(fields[col])
        cols.extend(["data_json", "created_ts_ms"])
        vals.extend([json.dumps(data, ensure_ascii=False, default=str), self._now_ms()])
        marks = ",".join("?" for _ in cols)
        self.connect().execute(
            f"INSERT OR REPLACE INTO lf_m6_metrics_minute ({','.join(cols)})"
            f" VALUES ({marks})", tuple(vals))
        self.connect().commit()

    def latest_metrics(self, coins: Tuple[str, ...], before_ms: int) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for coin in coins:
            row = self.connect().execute(
                "SELECT * FROM lf_m6_metrics_minute WHERE coin=? AND ts_ms<=?"
                " ORDER BY ts_ms DESC LIMIT 1", (coin, int(before_ms))).fetchone()
            if row is not None:
                out[coin] = dict(row)
        return out

    def metric_at_or_before(self, coin: str, ts_ms: int,
                            tolerance_ms: int = MINUTE_MS) -> Optional[Dict[str, Any]]:
        row = self.connect().execute(
            "SELECT * FROM lf_m6_metrics_minute WHERE coin=? AND ts_ms<=?"
            " ORDER BY ts_ms DESC LIMIT 1", (coin, int(ts_ms))).fetchone()
        if row is None:
            return None
        out = dict(row)
        if int(ts_ms) - int(out["ts_ms"]) > tolerance_ms:
            return None
        return out

    def metric_history(self, coin: str, field: str, start_ms: int, end_ms: int) -> List[Tuple[int, float]]:
        if field not in METRIC_COLUMNS:
            raise ValueError(f"unknown metric field {field}")
        rows = self.connect().execute(
            f"SELECT ts_ms,{field} v FROM lf_m6_metrics_minute"
            " WHERE coin=? AND ts_ms>=? AND ts_ms<? AND v IS NOT NULL"
            " ORDER BY ts_ms", (coin, int(start_ms), int(end_ms))).fetchall()
        return [(int(r["ts_ms"]), float(r["v"])) for r in rows]

    # -- percentile event detector -------------------------------------------

    def evaluate_detector(self, coin: str, current: Dict[str, Any], now_ms: int) -> Dict[str, Any]:
        """Rolling 24h percentile detector (spec §4, pre-registered):

        fire iff a price variation passes p99.9 OR two or more DIFFERENT
        metrics pass p99. Each metric counts only with >=6h of its own
        history in the window; rows are strictly before the current minute.
        """
        now = int(now_ms)
        start = now - DETECTOR_LOOKBACK_MS
        current_ts = int(current.get("ts_ms") or now)
        min_rows = int(DETECTOR_MIN_HISTORY_MS / MINUTE_MS)
        # field -> (solo percentile or None, multi-count percentile)
        fields = {
            "price_1m": ("price_abs_chg_1m_pct", 99.9),
            "price_5m": ("price_abs_chg_5m_pct", 99.9),
            "volume": ("volume_5m", None),
            "liquidations": ("liquidations_5m_usd", None),
            "oi": ("oi_abs_chg_5m_pct", None),
            "book": ("book_imbalance_25bp_abs", None),
        }
        details: Dict[str, Any] = {}
        p99_hits: List[str] = []
        p999_price_hit = False
        any_eligible = False
        for key, (field, solo_pct) in fields.items():
            hist = self.metric_history(coin, field, start, current_ts)
            values = [v for _ts, v in hist]
            earliest = min((ts for ts, _v in hist), default=None)
            eligible = (earliest is not None
                        and earliest <= current_ts - DETECTOR_MIN_HISTORY_MS
                        and len(values) >= min_rows)
            any_eligible = any_eligible or eligible
            value = current.get(field)
            try:
                value_f = float(value) if value is not None else None
            except (TypeError, ValueError):
                value_f = None
            threshold99 = nearest_rank(values, 99.0) if eligible else None
            threshold_solo = (nearest_rank(values, solo_pct)
                              if eligible and solo_pct is not None else None)
            hit99 = bool(eligible and threshold99 is not None
                         and value_f is not None and value_f > float(threshold99))
            hit_solo = bool(eligible and threshold_solo is not None
                            and value_f is not None and value_f > float(threshold_solo))
            if hit99:
                p99_hits.append(key)
            if hit_solo:
                p999_price_hit = True
            details[key] = {"field": field, "value": value,
                            "threshold99": threshold99,
                            "threshold_solo": threshold_solo,
                            "hit99": hit99, "hit_solo": hit_solo,
                            "eligible": eligible,
                            "history_points": len(values)}
        if not any_eligible:
            return {"fired": False, "cause": "insufficient_history",
                    "categories": [], "details": details}
        categories: List[str] = []
        if p999_price_hit:
            categories.append("price_move_p999")
        multi = len(p99_hits) >= 2
        if multi:
            categories.append("multi_p99")
        fired = p999_price_hit or multi
        cause = "+".join(categories) if categories else "no_trigger"
        return {"fired": fired, "cause": cause, "categories": categories,
                "details": details,
                "metrics_at_p99": list(p99_hits)}

    # -- events ----------------------------------------------------------------

    def insert_event(self, ts_ms: int, coin: str, cause: str,
                     metrics: Dict[str, Any], status: str,
                     percentiles: Optional[Dict[str, Any]] = None,
                     status_detail: Optional[str] = None) -> int:
        cur = self.connect().execute(
            "INSERT INTO lf_m6_events (ts_ms,coin,cause,metrics_json,percentiles_json,"
            " status,status_detail,created_ts_ms) VALUES (?,?,?,?,?,?,?,?)",
            (int(ts_ms), coin, cause,
             json.dumps(metrics, ensure_ascii=False, default=str),
             json.dumps(percentiles or {}, ensure_ascii=False, default=str),
             status, status_detail, self._now_ms()))
        self.connect().commit()
        return int(cur.lastrowid)

    def update_event_status(self, event_id: int, status: str,
                            cause: Optional[str] = None,
                            decision_id: Optional[int] = None) -> None:
        self.connect().execute(
            "UPDATE lf_m6_events SET status=?, status_detail=?, decision_id=?"
            " WHERE id=?", (status, cause, decision_id, int(event_id)))
        self.connect().commit()

    def get_event(self, event_id: int) -> Optional[Dict[str, Any]]:
        row = self.connect().execute(
            "SELECT * FROM lf_m6_events WHERE id=?", (int(event_id),)).fetchone()
        return dict(row) if row is not None else None

    def event_gate_cause(self, coin: str, now_ms: int, day_cost_usd: float,
                         exclude_event_id: Optional[int] = None,
                         as_of_ms: Optional[int] = None) -> Optional[str]:
        if float(day_cost_usd) >= DAILY_COST_CAP_USD:
            return "cost_cap"
        day = utc_day(now_ms)
        if self.count_event_calls(day) >= MAX_EVENT_CALLS_PER_DAY:
            return "daily_event_cap"
        # Owner audit 2026-12-23: the 5-minute pause counts from the last
        # event that GENERATED a call or is still queued ('called' /
        # 'triggered') — never from suppressed or expired ones, which never
        # cost anything. ``as_of_ms`` caps the reference window: a queued
        # event being evaluated is never suppressed by a LATER event.
        sql = ("SELECT MAX(ts_ms) m FROM lf_m6_events WHERE coin=?"
               " AND status IN ('called','triggered')")
        args: List[Any] = [coin]
        if exclude_event_id is not None:
            sql += " AND id<>?"
            args.append(int(exclude_event_id))
        if as_of_ms is not None:
            sql += " AND ts_ms<=?"
            args.append(int(as_of_ms))
        row = self.connect().execute(sql, tuple(args)).fetchone()
        if row is not None and row["m"] is not None:
            age = int(now_ms) - int(row["m"])
            if age < EVENT_COOLDOWN_MS:
                return "event_cooldown"
        return None

    # -- decisions ---------------------------------------------------------------

    def insert_decision(self, ts_ms: int, kind: str, decision_key: str, day: str,
                        agent_version: str, input_hash: str,
                        input_payload: Dict[str, Any], raw_response: Optional[Dict[str, Any]],
                        final_actions: Dict[str, Any], decision_status: str,
                        cost_usd: float = 0.0, call_attempted: int = 0,
                        event_id: Optional[int] = None,
                        prompt_sha256: str = "", model: str = "",
                        params: Optional[Dict[str, Any]] = None,
                        reasoning: Optional[str] = None,
                        tokens_in: Optional[int] = None,
                        tokens_out: Optional[int] = None,
                        latency_ms: Optional[int] = None,
                        cause: Optional[str] = None,
                        data_ts_ms: Optional[int] = None,
                        execution: Optional[Dict[str, Any]] = None,
                        empty_retry: int = 0) -> int:
        text = canonical_json(input_payload or {})
        compressed = zlib.compress(text.encode("utf-8"))
        cur = self.connect().execute(
            "INSERT INTO lf_m6_decisions (ts_ms,kind,decision_key,day,event_id,"
            " agent_version,input_hash,input_zlib,input_uncompressed_bytes,prompt_sha256,"
            " model,params_json,raw_response_json,reasoning,tokens_in,tokens_out,cost_usd,"
            " latency_ms,final_actions_json,decision_status,cause,data_ts_ms,execution_json,"
            " empty_retry,call_attempted,created_ts_ms)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(ts_ms), kind, decision_key, day, event_id, agent_version,
             input_hash or sha256_text(text), compressed, len(text.encode("utf-8")),
             prompt_sha256, model,
             json.dumps(params or {}, ensure_ascii=False, default=str),
             json.dumps(raw_response, ensure_ascii=False, default=str)
             if raw_response is not None else None,
             reasoning, tokens_in, tokens_out, float(cost_usd), latency_ms,
             json.dumps(final_actions or {}, ensure_ascii=False, default=str),
             decision_status, cause, data_ts_ms,
             json.dumps(execution or {}, ensure_ascii=False, default=str),
             int(empty_retry), int(call_attempted), self._now_ms()))
        self.connect().commit()
        return int(cur.lastrowid)

    def latest_decision(self) -> Optional[Dict[str, Any]]:
        row = self.connect().execute(
            "SELECT * FROM lf_m6_decisions ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row is not None else None

    def decision_by_key(self, decision_key: str) -> Optional[Dict[str, Any]]:
        row = self.connect().execute(
            "SELECT * FROM lf_m6_decisions WHERE decision_key=?",
            (decision_key,)).fetchone()
        return dict(row) if row is not None else None

    def daily_cost_usd(self, day: str) -> float:
        row = self.connect().execute(
            "SELECT COALESCE(SUM(cost_usd),0) s FROM lf_m6_decisions WHERE day=?",
            (day,)).fetchone()
        return float(row["s"] or 0.0)

    def count_event_calls(self, day: str) -> int:
        row = self.connect().execute(
            "SELECT COUNT(*) n FROM lf_m6_decisions"
            " WHERE day=? AND kind='event' AND call_attempted=1", (day,)).fetchone()
        return int(row["n"] or 0)

    def decisions_for_coin(self, coin: str, limit: int = 6) -> List[Dict[str, Any]]:
        rows = self.connect().execute(
            "SELECT ts_ms,kind,decision_status,cause,final_actions_json,cost_usd,"
            "execution_json"
            " FROM lf_m6_decisions ORDER BY ts_ms DESC LIMIT 200").fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            try:
                actions = json.loads(row["final_actions_json"] or "{}")
            except Exception:
                continue
            action = actions.get(coin)
            if not isinstance(action, dict):
                continue
            execution: Dict[str, Any] = {"status": None, "cause": None}
            try:
                ex_all = json.loads(row["execution_json"] or "{}")
                ex_coin = ex_all.get(coin)
                if isinstance(ex_coin, dict):
                    execution = {"status": ex_coin.get("status"),
                                 "cause": ex_coin.get("cause")}
            except Exception:
                pass
            out.append({"ts_ms": int(row["ts_ms"]), "kind": row["kind"],
                        "status": row["decision_status"], "cause": row["cause"],
                        "action": action.get("action"),
                        "confidence": action.get("confidence"),
                        "reason": action.get("reason"),
                        "execution": execution,
                        "cost_usd": float(row["cost_usd"] or 0.0)})
            if len(out) >= int(limit):
                break
        return out

    # -- memory / meta -------------------------------------------------------------

    def memory_get(self, coin: str) -> Dict[str, Optional[str]]:
        row = self.connect().execute(
            "SELECT * FROM lf_m6_memory WHERE coin=?", (coin,)).fetchone()
        if row is None:
            return {"watching_for": None, "invalidation": None, "updated_ts_ms": None}
        return dict(row)

    def memory_set(self, coin: str, watching_for: Optional[str],
                   invalidation: Optional[str], ts_ms: int) -> None:
        self.connect().execute(
            "INSERT OR REPLACE INTO lf_m6_memory (coin,watching_for,invalidation,updated_ts_ms)"
            " VALUES (?,?,?,?)", (coin, watching_for, invalidation, int(ts_ms)))
        self.connect().commit()

    def meta_get(self, key: str) -> Optional[str]:
        row = self.connect().execute(
            "SELECT value FROM lf_m6_meta WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def meta_set(self, key: str, value: str) -> None:
        self.connect().execute(
            "INSERT OR REPLACE INTO lf_m6_meta (key,value) VALUES (?,?)", (key, value))
        self.connect().commit()

    # -- LF context extracts (M6 v2) ---------------------------------------------

    def insert_lf_context(self, ts_ms: int, source: str, coin: Optional[str],
                          as_of: Optional[str], payload: Dict[str, Any]) -> int:
        """Persist one compact extract. Raw responses never land here."""
        cur = self.connect().execute(
            "INSERT INTO lf_m6_lf_context (ts_ms,source,coin,as_of,payload_json,"
            "created_ts_ms) VALUES (?,?,?,?,?,?)",
            (int(ts_ms), source, coin or "", as_of,
             json.dumps(payload or {}, ensure_ascii=False, default=str),
             self._now_ms()))
        self.connect().commit()
        return int(cur.lastrowid)

    def latest_lf_context(self, source: str, coin: Optional[str],
                          before_ms: int) -> Optional[Dict[str, Any]]:
        """The newest extract of one source at or before an instant — never
        anything collected after it (no look-ahead)."""
        row = self.connect().execute(
            "SELECT * FROM lf_m6_lf_context WHERE source=? AND coin=? AND ts_ms<=?"
            " ORDER BY ts_ms DESC LIMIT 1",
            (source, coin or "", int(before_ms))).fetchone()
        return dict(row) if row is not None else None

    # -- public-HL request accounting ----------------------------------------------

    def record_hl_request(self, ts_ms: int, endpoint: str, coin: Optional[str],
                          status: str, bytes_count: int, weight: float,
                          latency_ms: Optional[int] = None,
                          error: Optional[str] = None) -> None:
        self.connect().execute(
            "INSERT INTO lf_m6_hl_requests (ts_ms,endpoint,coin,status,bytes,weight,latency_ms,error)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (int(ts_ms), endpoint, coin, status, int(bytes_count), float(weight),
             latency_ms, error))
        self.connect().commit()

    def hl_request_stats(self, start_ms: int, end_ms: int) -> Dict[str, Any]:
        row = self.connect().execute(
            "SELECT COUNT(*) n, COALESCE(SUM(bytes),0) b, COALESCE(SUM(weight),0) w"
            " FROM lf_m6_hl_requests WHERE ts_ms>=? AND ts_ms<=? AND status='ok'",
            (int(start_ms), int(end_ms))).fetchone()
        return {"requests": int(row["n"] or 0), "bytes": int(row["b"] or 0),
                "weight": float(row["w"] or 0.0)}
