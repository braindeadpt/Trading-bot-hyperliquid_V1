"""Liquidate.Fun M4 — fixed-parameter Marin LLM judge (paper-only).

Frozen prereg §M4/§7.7 contract:

- one Marin call per aligned 15-minute cycle, covering BTC/ETH/SOL together;
- model ``deepseek-v4.1-flash-1214``, reasoning on (the model exposes
  ``reasoning_content`` by default), temperature 0, max_tokens 8000, strict
  JSON-schema output;
- the input is exactly the versioned ``lf_agent_input_v1`` package assembled
  from recorder.db — this module NEVER calls the Liquidate.Fun API and never
  imports any order/execution client;
- output per symbol: action in {long, short, wait}, confidence 0–1, mandatory
  reason, and exactly sl_pct=1.0 / tp_pct=1.5. Invalid output degrades that
  symbol to ``wait`` with the cause recorded; Marin/input failures are
  ``not_decided`` rows and are never backfilled;
- cost is accounted with the frozen §7.7 prices: 0.027 USD/M input tokens and
  0.16 USD/M output tokens. M4 has no spending cap; only a low-credit alert.

The module is deliberately import-light. It does not import ``exchanges``,
``core``, execution, order, or trading-engine code.
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
import zlib
from datetime import datetime, timezone
from numbers import Real
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .agent_input import (
    INPUT_VERSION,
    assemble_agent_input,
    canonical_json,
    sha256_text,
)
from .marin_client import (
    DEFAULT_MODEL,
    MarinAuthError,
    MarinClient,
    MarinKeyMissing,
    MarinResponseError,
    MarinUnavailable,
)
from .models import COINS

logger = logging.getLogger(__name__)

DECISION_PERIOD_MS = 15 * 60 * 1000
SL_PCT = 1.0
TP_PCT = 1.5
MIN_CONFIDENCE = 0.60
INPUT_COST_USD_PER_MTOK = 0.027
OUTPUT_COST_USD_PER_MTOK = 0.16
LOW_CREDIT_ALERT_USD = 5.0
PROVIDER = "marin"
DEFAULT_PROMPT_PATH = Path("prompts/lf_agent_v1.md")
DEFAULT_PAPER_DB = Path("data/liquidatefun/paper.db")

FIXED_PARAMS: Dict[str, Any] = {
    "temperature": 0.0,
    "max_tokens": 8000,
    "reasoning": "on",
}

_SYMBOL_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "action": {"type": "string", "enum": ["long", "short", "wait"]},
        "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "reason": {"type": "string", "minLength": 1},
        "sl_pct": {"type": "number"},
        "tp_pct": {"type": "number"},
    },
    "required": ["action", "confidence", "reason", "sl_pct", "tp_pct"],
}

RESPONSE_FORMAT: Dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "lf_agent_decisions_v1",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "decisions": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {coin: _SYMBOL_SCHEMA for coin in COINS},
                    "required": list(COINS),
                }
            },
            "required": ["decisions"],
        },
    },
}

# The strict schema is itself a fixed response parameter: archive it in full
# (plus a convenience hash) so every decision row is self-contained and any
# schema edit necessarily creates a new agent_version.
FIXED_PARAMS["response_format"] = RESPONSE_FORMAT
FIXED_PARAMS["response_format_sha256"] = sha256_text(canonical_json(RESPONSE_FORMAT))

_AGENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS lf_agent_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    cycle_ts_ms INTEGER NOT NULL UNIQUE,
    day TEXT NOT NULL,
    agent_version TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    input_zlib BLOB NOT NULL,
    input_uncompressed_bytes INTEGER NOT NULL,
    prompt_sha256 TEXT NOT NULL,
    model TEXT NOT NULL,
    params_json TEXT NOT NULL,
    raw_response_json TEXT,
    reasoning TEXT,
    tokens_in INTEGER,
    tokens_out INTEGER,
    cost_usd REAL NOT NULL DEFAULT 0,
    latency_ms INTEGER,
    final_actions_json TEXT NOT NULL,
    decision_status TEXT NOT NULL,
    cause TEXT,
    created_ts_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lf_agent_decisions_ts ON lf_agent_decisions(ts_ms);
CREATE INDEX IF NOT EXISTS idx_lf_agent_decisions_day ON lf_agent_decisions(day);
CREATE TABLE IF NOT EXISTS lf_agent_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def utc_day_from_ms(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def compute_cost_usd(tokens_in: Optional[int], tokens_out: Optional[int]) -> float:
    """Frozen §7.7 accounting — provider-reported cost is not authoritative."""
    tin = float(tokens_in or 0)
    tout = float(tokens_out or 0)
    return (tin / 1_000_000.0 * INPUT_COST_USD_PER_MTOK
            + tout / 1_000_000.0 * OUTPUT_COST_USD_PER_MTOK)


def compute_agent_version(model: str, params: Dict[str, Any],
                          prompt_sha256: str, input_version: str) -> str:
    version_payload = {
        "provider": PROVIDER,
        "model": model,
        "params": params,
        "prompt_sha256": prompt_sha256,
        "input_version": input_version,
    }
    return sha256_text(canonical_json(version_payload))


def load_prompt(prompt_path: Path = DEFAULT_PROMPT_PATH) -> Tuple[str, str]:
    text = Path(prompt_path).read_text(encoding="utf-8")
    return text, sha256_text(text)


def _wait_action(cause: str, model_action: Optional[str] = None,
                 model_confidence: Optional[float] = None,
                 reason: Optional[str] = None) -> Dict[str, Any]:
    return {
        "action": "wait",
        "confidence": model_confidence if model_confidence is not None else 0.0,
        "reason": reason or f"wait forced by validation: {cause}",
        "sl_pct": SL_PCT,
        "tp_pct": TP_PCT,
        "cause": cause,
        "model_action": model_action,
        "model_confidence": model_confidence,
    }


def validate_agent_output(content: str,
                          coins: Tuple[str, ...] = COINS) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """Validate strict model JSON and degrade invalid symbols to ``wait``.

    Returns ``(final_actions, causes)``. A syntactically invalid document means
    every symbol waits with ``invalid_json``; per-symbol violations are isolated
    so one malformed symbol never contaminates valid siblings.
    """
    try:
        doc = json.loads(content)
    except Exception:
        return ({coin: _wait_action("invalid_json") for coin in coins}, ["invalid_json"])
    causes: List[str] = []
    if not isinstance(doc, dict) or set(doc.keys()) != {"decisions"}:
        causes.append("invalid_top_level")
        return ({coin: _wait_action("invalid_top_level") for coin in coins}, causes)
    decisions = doc.get("decisions")
    if not isinstance(decisions, dict):
        causes.append("invalid_decisions_object")
        return ({coin: _wait_action("invalid_decisions_object") for coin in coins}, causes)
    if set(decisions.keys()) != set(coins):
        causes.append("invalid_symbol_set")
        return ({coin: _wait_action("invalid_symbol_set") for coin in coins}, causes)

    final: Dict[str, Dict[str, Any]] = {}
    for coin in coins:
        item = decisions.get(coin)
        if not isinstance(item, dict):
            final[coin] = _wait_action("invalid_symbol_object")
            causes.append(f"{coin}:invalid_symbol_object")
            continue
        if set(item.keys()) != {"action", "confidence", "reason", "sl_pct", "tp_pct"}:
            final[coin] = _wait_action("invalid_symbol_keys")
            causes.append(f"{coin}:invalid_symbol_keys")
            continue
        action = item.get("action")
        conf_raw = item.get("confidence")
        reason = item.get("reason")
        sl = item.get("sl_pct")
        tp = item.get("tp_pct")
        conf = float(conf_raw) if isinstance(conf_raw, Real) and not isinstance(conf_raw, bool) else None
        model_action = action if isinstance(action, str) else None

        if action not in ("long", "short", "wait"):
            final[coin] = _wait_action("invalid_action", model_action=model_action,
                                       model_confidence=conf)
            causes.append(f"{coin}:invalid_action")
            continue
        if conf is None or not math.isfinite(conf) or conf < 0.0 or conf > 1.0:
            final[coin] = _wait_action("invalid_confidence", model_action=model_action)
            causes.append(f"{coin}:invalid_confidence")
            continue
        if not isinstance(reason, str) or not reason.strip():
            final[coin] = _wait_action("missing_reason", model_action=model_action,
                                       model_confidence=conf)
            causes.append(f"{coin}:missing_reason")
            continue
        if sl != SL_PCT or tp != TP_PCT:
            final[coin] = _wait_action("invalid_exit_bounds", model_action=model_action,
                                       model_confidence=conf, reason=reason.strip())
            causes.append(f"{coin}:invalid_exit_bounds")
            continue
        if action in ("long", "short") and conf < MIN_CONFIDENCE:
            final[coin] = _wait_action("low_confidence", model_action=model_action,
                                       model_confidence=conf, reason=reason.strip())
            causes.append(f"{coin}:low_confidence")
            continue
        final[coin] = {
            "action": action,
            "confidence": conf,
            "reason": reason.strip(),
            "sl_pct": SL_PCT,
            "tp_pct": TP_PCT,
            "cause": None,
            "model_action": action,
            "model_confidence": conf,
        }
    return final, sorted(set(causes))


def marin_failure_cause(exc: BaseException) -> str:
    """Stable machine-readable cause taxonomy for Marin/input failures."""
    text = str(exc).lower()
    if isinstance(exc, MarinKeyMissing):
        return "marin_key_missing"
    if isinstance(exc, MarinAuthError):
        if any(w in text for w in ("credit", "balance", "payment", "insufficient")):
            return "credit_exhausted"
        return f"marin_http_{exc.status}"
    if isinstance(exc, MarinUnavailable):
        if "http 429" in text:
            return "marin_http_429"
        if any(f"http {code}" in text for code in (500, 502, 503, 504)):
            for code in (500, 502, 503, 504):
                if f"http {code}" in text:
                    return f"marin_http_{code}"
        if "timeout" in text or "timed out" in text:
            return "marin_timeout"
        return "marin_unavailable"
    if isinstance(exc, TimeoutError) or "timed out" in text or "timeout" in text:
        return "marin_timeout"
    if isinstance(exc, MarinResponseError):
        if "model mismatch" in text:
            return "model_mismatch"
        if any(w in text for w in ("credit", "balance", "payment required", "insufficient")):
            return "credit_exhausted"
        if "retired" in text or "deprecated" in text or "http 404" in text or "http 410" in text:
            return "model_retired"
        if "unexpected http" in text:
            for token in text.replace(":", " ").split():
                if token.isdigit() and len(token) == 3:
                    return f"marin_http_{token}"
        return "marin_invalid_response"
    return type(exc).__name__


class LiquidateFunAgent:
    """One fixed M4 judge. All time and IO are injectable for tests."""

    def __init__(
        self,
        client: MarinClient,
        *,
        db_path: Path = DEFAULT_PAPER_DB,
        recorder_db: Path = Path("data/liquidatefun/recorder.db"),
        prompt_path: Path = DEFAULT_PROMPT_PATH,
        coins: Tuple[str, ...] = COINS,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        notifier: Optional[Callable[[str], None]] = None,
        initial_credit_usd: Optional[float] = None,
    ) -> None:
        self.client = client
        self.db_path = Path(db_path)
        self.recorder_db = Path(recorder_db)
        self.prompt_path = Path(prompt_path)
        self.coins = tuple(coins)
        self._now_ms = now_ms
        self._notifier = notifier
        self._initial_credit_usd = initial_credit_usd
        self.prompt_text, self.prompt_sha256 = load_prompt(self.prompt_path)
        self.model = DEFAULT_MODEL
        self.params = dict(FIXED_PARAMS)
        self.agent_version = compute_agent_version(
            self.model, self.params, self.prompt_sha256, INPUT_VERSION)
        self._con: Optional[sqlite3.Connection] = None

    # -- storage --------------------------------------------------------------

    def connect(self) -> sqlite3.Connection:
        if self._con is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._con = sqlite3.connect(str(self.db_path), timeout=10.0)
            self._con.row_factory = sqlite3.Row
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA synchronous=NORMAL")
            self._con.executescript(_AGENT_SCHEMA)
            self._con.commit()
        return self._con

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    def daily_cost_usd(self, ts_ms: int) -> float:
        row = self.connect().execute(
            "SELECT COALESCE(SUM(cost_usd),0) AS c FROM lf_agent_decisions WHERE day=?",
            (utc_day_from_ms(ts_ms),)).fetchone()
        return float(row["c"] or 0.0)

    def cumulative_cost_usd(self) -> float:
        row = self.connect().execute(
            "SELECT COALESCE(SUM(cost_usd),0) AS c FROM lf_agent_decisions").fetchone()
        return float(row["c"] or 0.0)

    def existing_decision(self, cycle_ts_ms: int) -> Optional[Dict[str, Any]]:
        row = self.connect().execute(
            "SELECT * FROM lf_agent_decisions WHERE cycle_ts_ms=?",
            (int(cycle_ts_ms),)).fetchone()
        return dict(row) if row is not None else None

    def _insert_decision(self, *, ts_ms: int, cycle_ts_ms: int,
                         input_payload: Dict[str, Any], input_hash: str,
                         input_uncompressed_bytes: int,
                         raw_response: Optional[Dict[str, Any]],
                         reasoning: Optional[str], tokens_in: Optional[int],
                         tokens_out: Optional[int], cost_usd: float,
                         latency_ms: Optional[int],
                         final_actions: Dict[str, Dict[str, Any]],
                         decision_status: str, cause: Optional[str]) -> None:
        blob = zlib.compress(canonical_json(input_payload).encode("utf-8"))
        self.connect().execute(
            "INSERT INTO lf_agent_decisions (ts_ms, cycle_ts_ms, day, agent_version,"
            " input_hash, input_zlib, input_uncompressed_bytes, prompt_sha256, model,"
            " params_json, raw_response_json, reasoning, tokens_in, tokens_out,"
            " cost_usd, latency_ms, final_actions_json, decision_status, cause,"
            " created_ts_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(ts_ms), int(cycle_ts_ms), utc_day_from_ms(cycle_ts_ms),
             self.agent_version, input_hash, blob, int(input_uncompressed_bytes),
             self.prompt_sha256, self.model, canonical_json(self.params),
             json.dumps(raw_response, ensure_ascii=False, default=str) if raw_response is not None else None,
             reasoning, tokens_in, tokens_out, float(cost_usd), latency_ms,
             canonical_json(final_actions), decision_status, cause, int(self._now_ms())))
        self.connect().commit()

    # -- decision cycle ---------------------------------------------------------

    def decide_once(self, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Execute exactly one 15-minute decision row for the current cycle.

        A row already present for the cycle is returned without a second Marin
        call — failures and waits are never backfilled or rewritten.
        """
        now = int(now_ms if now_ms is not None else self._now_ms())
        cycle_ts = now - (now % DECISION_PERIOD_MS)
        existing = self.existing_decision(cycle_ts)
        if existing is not None:
            return {"status": "existing", "cycle_ts_ms": cycle_ts,
                    "decision_status": existing["decision_status"],
                    "cause": existing["cause"]}

        started = time.perf_counter()
        try:
            # ``now`` is the real decision instant used for the frozen
            # as_of/freshness test. ``cycle_ts`` is only the stable 15-minute
            # slot identifier; using the exact boundary here would exclude
            # the current slot's recorder rows, which are collected seconds
            # after that boundary.
            assembled = assemble_agent_input(self.recorder_db, now, self.coins)
        except Exception as exc:  # recorder.db absent/corrupt — degraded input
            payload = {"input_version": INPUT_VERSION, "ts_ms": cycle_ts, "coins": {},
                       "degraded_causes": ["input_unavailable"]}
            final_actions = {coin: _wait_action("input_unavailable") for coin in self.coins}
            cause = f"input_unavailable:{type(exc).__name__}"
            self._insert_decision(
                ts_ms=now, cycle_ts_ms=cycle_ts, input_payload=payload,
                input_hash=sha256_text(canonical_json(payload)),
                input_uncompressed_bytes=len(canonical_json(payload).encode("utf-8")),
                raw_response=None, reasoning=None, tokens_in=None, tokens_out=None,
                cost_usd=0.0, latency_ms=None, final_actions=final_actions,
                decision_status="not_decided", cause=cause)
            return {"status": "written", "ts_ms": now, "cycle_ts_ms": cycle_ts,
                    "decision_status": "not_decided", "cause": cause}

        final_actions = {coin: _wait_action("input_degraded") for coin in self.coins}
        if assembled.causes:
            cause = "input_degraded:" + ";".join(assembled.causes)
            self._insert_decision(
                ts_ms=now, cycle_ts_ms=cycle_ts, input_payload=assembled.payload,
                input_hash=assembled.input_hash,
                input_uncompressed_bytes=assembled.uncompressed_bytes,
                raw_response=None, reasoning=None, tokens_in=None, tokens_out=None,
                cost_usd=0.0, latency_ms=None, final_actions=final_actions,
                decision_status="not_decided", cause=cause)
            return {"status": "written", "ts_ms": now, "cycle_ts_ms": cycle_ts,
                    "decision_status": "not_decided", "cause": cause}

        messages = [
            {"role": "system", "content": self.prompt_text},
            {"role": "user", "content": canonical_json(assembled.payload)},
        ]
        raw_response: Optional[Dict[str, Any]] = None
        reasoning: Optional[str] = None
        tokens_in: Optional[int] = None
        tokens_out: Optional[int] = None
        cost_usd = 0.0
        latency_ms: Optional[int] = None
        try:
            answer = self.client.chat_completion(
                messages,
                model=self.model,
                temperature=float(self.params["temperature"]),
                max_tokens=int(self.params["max_tokens"]),
                response_format=RESPONSE_FORMAT,
            )
            if answer.model != self.model:
                raise MarinResponseError(
                    f"model mismatch: requested {self.model}, got {answer.model}")
            latency_ms = int((time.perf_counter() - started) * 1000)
            raw_response = answer.raw
            reasoning = answer.reasoning
            usage = answer.usage if isinstance(answer.usage, dict) else {}
            tokens_in = _token_count(usage, "prompt_tokens", "input_tokens")
            tokens_out = _token_count(usage, "completion_tokens", "output_tokens")
            cost_usd = compute_cost_usd(tokens_in, tokens_out)
            final_actions, validation_causes = validate_agent_output(answer.content, self.coins)
            cause = ";".join(validation_causes) if validation_causes else None
            decision_status = "decided"
        except Exception as exc:  # Marin failure is a row, never an exception escape
            latency_ms = int((time.perf_counter() - started) * 1000)
            failure = marin_failure_cause(exc)
            cause = failure
            decision_status = "not_decided"
            final_actions = {coin: _wait_action(failure) for coin in self.coins}
            logger.warning("M4 Marin %s: %s", failure, type(exc).__name__)

        self._insert_decision(
            ts_ms=now, cycle_ts_ms=cycle_ts, input_payload=assembled.payload,
            input_hash=assembled.input_hash,
            input_uncompressed_bytes=assembled.uncompressed_bytes,
            raw_response=raw_response, reasoning=reasoning,
            tokens_in=tokens_in, tokens_out=tokens_out, cost_usd=cost_usd,
            latency_ms=latency_ms, final_actions=final_actions,
            decision_status=decision_status, cause=cause)
        self._maybe_alert_low_credit(now)
        return {"status": "written", "ts_ms": now, "cycle_ts_ms": cycle_ts,
                "decision_status": decision_status, "cause": cause,
                "cost_usd": cost_usd, "tokens_in": tokens_in,
                "tokens_out": tokens_out, "input_hash": assembled.input_hash,
                "input_uncompressed_bytes": assembled.uncompressed_bytes,
                "input_compressed_bytes": assembled.compressed_bytes}

    def _m6_cost_usd(self) -> float:
        """M6's share of the shared Marin credit — lf_m6_decisions lives in
        m6/m6.db. Same fail-soft contract as M5: absent/corrupt/migrating DB
        yields 0.0 rather than blocking decisions or fabricating an alert."""
        try:
            m6_db = self.db_path.parent / "m6" / "m6.db"
            if not m6_db.exists():
                return 0.0
            con = sqlite3.connect(f"file:{m6_db}?mode=ro", uri=True, timeout=2.0)
            try:
                row = con.execute(
                    "SELECT COALESCE(SUM(cost_usd),0) FROM lf_m6_decisions").fetchone()
                return float(row[0] or 0.0)
            finally:
                con.close()
        except sqlite3.Error:
            return 0.0

    def _m5_cost_usd(self) -> float:
        """M5's share of the shared Marin credit — lf_m5_sessions lives in
        m5/m5.db, a separate database the agent does not own. Fail-soft by
        contract: a missing/locked/migrating m5.db yields 0.0 (the alert
        degrades to M4-only rather than never firing or crashing decisions)."""
        try:
            m5_db = self.db_path.parent / "m5" / "m5.db"
            if not m5_db.exists():
                return 0.0
            con = sqlite3.connect(f"file:{m5_db}?mode=ro", uri=True, timeout=2.0)
            try:
                row = con.execute(
                    "SELECT COALESCE(SUM(cost_usd),0) FROM lf_m5_sessions").fetchone()
                return float(row[0] or 0.0)
            finally:
                con.close()
        except sqlite3.Error:
            return 0.0

    def _maybe_alert_low_credit(self, now_ms: int) -> None:
        """Best-effort notifier alert when estimated remaining credit is < 5 USD.

        Without a configured initial balance there is no estimate, so no alert
        is fabricated. The alert is rate-limited to once per UTC day.

        The $30 credit is SHARED between M4 (decision calls) and M5 (research
        sessions): the estimate sums both halves — M4-only accounting would
        report a healthier balance than reality once M5 sessions are running.
        """
        if self._initial_credit_usd is None or self._notifier is None:
            return
        m4_cost = self.cumulative_cost_usd()
        m5_cost = self._m5_cost_usd()
        m6_cost = self._m6_cost_usd()
        total_cost = m4_cost + m5_cost + m6_cost
        remaining = float(self._initial_credit_usd) - total_cost
        if remaining >= LOW_CREDIT_ALERT_USD:
            return
        day = utc_day_from_ms(now_ms)
        con = self.connect()
        row = con.execute("SELECT value FROM lf_agent_meta WHERE key='credit_alert_day'").fetchone()
        if row is not None and row["value"] == day:
            return
        message = (f"Liquidate.Fun M4+M5+M6: crédito Marin estimado "
                   f"{remaining:.4f} USD (< {LOW_CREDIT_ALERT_USD:.2f} USD); "
                   f"custo acumulado {total_cost:.6f} USD"
                   f" (M4 {m4_cost:.4f} + M5 {m5_cost:.4f} + M6 {m6_cost:.4f})")
        try:
            self._notifier(message)
            con.execute("INSERT OR REPLACE INTO lf_agent_meta (key,value) VALUES ('credit_alert_day',?)",
                        (day,))
            con.commit()
        except Exception as exc:  # alert failure must never affect decisions
            logger.warning("M4 low-credit alert failed: %s", type(exc).__name__)


def _token_count(usage: Dict[str, Any], *names: str) -> Optional[int]:
    for name in names:
        value = usage.get(name)
        if isinstance(value, Real) and not isinstance(value, bool):
            return int(value)
    return None


def ensure_agent_schema(db_path: Path) -> None:
    """Create the M4 decision tables in an existing/new paper.db."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=10.0)
    try:
        con.executescript(_AGENT_SCHEMA)
        con.commit()
    finally:
        con.close()
