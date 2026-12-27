"""M6 engine — minute vigil, deterministic exits, event/regular LLM decisions.

Two independent duties share this module but are run in separate threads by
its runner:

- the minute vigil collects public-HL metrics, scans SL/TP/hold through the
  shared paper ledger path and records detector triggers;
- the decision worker makes at most one Marin call at a time and executes
  valid actions through the same paper ledger.

The LLM is never in the stop/target/hold path.
"""
from __future__ import annotations

import json
import logging
import queue as queue_mod
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..agent import compute_cost_usd, marin_failure_cause, utc_day_from_ms
from ..agent_input import canonical_json, sha256_text
from ..benchmark import run_model_benchmark
from ..daemon import CYCLE_MS, MINUTE_MS, PaperDaemon
from ..marin_client import (
    DEFAULT_MODEL,
    MarinClient,
    MarinEmptyResponseError,
)
from ..models import COINS, EXPERIMENT_START_PATH, entries_open, experiment_started, experiment_window_end_ms, parse_window_end_ms
from ..paper import MATURITY_MS, PaperLedger, exit_fill_price
from .agent import (
    DEFAULT_PROMPT_PATH,
    FIXED_PARAMS,
    RESPONSE_FORMAT,
    RETRY_PARAMS,
    compute_m6_agent_version,
    load_prompt,
    validate_m6_output,
)
from .data import ALLMIDS_WEIGHT, HlPublicClient, M6DataCollector, assemble_m6_input
from .store import DAILY_COST_CAP_USD, M6Store

logger = logging.getLogger(__name__)

MODEL = "M6"
DECISION_LATE_MS = 90_000
CLOSE_COOLDOWN_MS = 15 * MINUTE_MS
MAX_ENTRIES_PER_COIN_DAY = 8
M6_SL_PCT = 1.0
M6_TP_PCT = 3.0
M6_HOLD_HOURS = 8.0
EVENT_ACTIVE_MS = 5 * MINUTE_MS
WATCH_OFFSET_MS = 5_000


def next_watch_ms(now_ms: int) -> int:
    """Next minute vigil instant: minute boundary + 5 seconds."""
    minute = (int(now_ms) // MINUTE_MS) * MINUTE_MS
    target = minute + WATCH_OFFSET_MS
    if target <= int(now_ms):
        target += MINUTE_MS
    return target


def m6_started(path: Path, now_ms: Optional[int] = None) -> bool:
    """True only with a valid owner-written ``m6_start.json``.

    Both contracted fields must exist; a future start date is not active.
    Missing/corrupt files are dry forever by construction.
    """
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(raw, dict):
        return False
    start_ms = parse_window_end_ms(raw.get("start_date"))
    commit = raw.get("amendment_commit")
    if start_ms is None or not isinstance(commit, str) or not commit.strip():
        return False
    if now_ms is not None and int(now_ms) < start_ms:
        return False
    return True


def _token_count(usage: Dict[str, Any], *names: str) -> Optional[int]:
    for name in names:
        value = usage.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
    return None


def _usage_tokens(usage: Optional[Dict[str, Any]]) -> Tuple[int, int]:
    usage = usage if isinstance(usage, dict) else {}
    tin = _token_count(usage, "prompt_tokens", "input_tokens") or 0
    tout = _token_count(usage, "completion_tokens", "output_tokens") or 0
    return tin, tout


def _fallback_actions(positions: Dict[str, Optional[Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    return {
        coin: {
            "action": "hold" if positions.get(coin) is not None else "wait",
            "model_action": None,
            "confidence": None,
            "reason": "",
            "watching_for": "",
            "invalidation": "",
            "validation_causes": [],
        }
        for coin in COINS
    }


class M6Engine:
    """M6 orchestration. All time and network dependencies are injectable."""

    def __init__(
        self,
        *,
        ledger: PaperLedger,
        store: M6Store,
        recorder_db: Path,
        bot_db: Path,
        hl_client: Optional[Any] = None,
        marin: Optional[MarinClient] = None,
        start_path: Path = EXPERIMENT_START_PATH,
        m6_start_path: Optional[Path] = None,
        prompt_path: Path = DEFAULT_PROMPT_PATH,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        event_queue: Optional[queue_mod.Queue] = None,
        lf_collector: Optional[Any] = None,
    ) -> None:
        self.ledger = ledger
        self.store = store
        self.recorder_db = Path(recorder_db)
        self.bot_db = Path(bot_db)
        self.start_path = Path(start_path)
        self.m6_start_path = Path(m6_start_path) if m6_start_path is not None else \
            self.start_path.parent / "m6_start.json"
        self._now_ms = now_ms
        self.hl_client = hl_client or HlPublicClient()
        self.marin = marin or MarinClient(timeout_s=60.0, max_retries=0)
        self.prompt_text = load_prompt(prompt_path)
        self.prompt_sha256 = sha256_text(self.prompt_text)
        self.agent_version = compute_m6_agent_version(self.prompt_text)
        self.collector = M6DataCollector(
            self.hl_client, self.bot_db, self.store, now_ms=now_ms)
        self.infra = PaperDaemon(
            ledger, recorder_db=self.recorder_db, bot_db=self.bot_db,
            start_path=self.start_path, models=(), now_ms=now_ms)
        self.event_queue = event_queue if event_queue is not None else queue_mod.Queue()
        self.lf_collector = lf_collector

    def close(self) -> None:
        self.infra.close()

    def dry(self, now_ms: Optional[int] = None) -> bool:
        now = int(now_ms if now_ms is not None else self._now_ms())
        return (not experiment_started(self.start_path)
                or not m6_started(self.m6_start_path, now))

    # -- minute vigil: metrics, exits, state, events ----------------------------

    def _run_benchmark(self) -> Optional[Dict[str, Any]]:
        try:
            return run_model_benchmark(
                self.ledger, self.infra.recorder_db, self.infra.bot_db, MODEL,
                start_path=self.start_path)
        except Exception as exc:  # noqa: BLE001 — evidence failure never stops trading
            logger.error("M6 benchmark crashed: %s: %s", type(exc).__name__, exc)
            return None

    def _ensure_benchmark_recorded(self, t_ms: int) -> None:
        if (self.store.meta_get("final_benchmark") is not None
                and self.ledger.latest_benchmark(MODEL) is not None):
            return
        result = self._run_benchmark()
        if result is not None:
            self.store.meta_set("final_benchmark",
                                json.dumps(result, ensure_ascii=False, default=str))
            self.ledger.record_benchmark(MODEL, int(t_ms), result)

    def _ensure_window_benchmark(self, t_ms: int) -> bool:
        end_ms = experiment_window_end_ms(self.start_path)
        if end_ms is None or int(t_ms) < end_ms:
            return False
        if self.ledger.open_positions(MODEL):
            return False
        if (self.store.meta_get("final_benchmark") is not None
                and self.ledger.latest_benchmark(MODEL) is not None):
            return False
        result = self._run_benchmark()
        if result is None:
            return False
        self.store.meta_set("final_benchmark",
                            json.dumps(result, ensure_ascii=False, default=str))
        self.ledger.record_benchmark(MODEL, int(t_ms), result)
        return True

    def _advance_state_and_exits(self, t: int, metrics: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        led = self.ledger
        summary: Dict[str, Any] = {}
        st = led.get_state(MODEL)
        state = st["state"]
        summary["state_in"] = state
        if state in ("closed", "inconclusive"):
            # Retry missing evidence only. A terminal book stays terminal.
            if self._ensure_window_benchmark(t):
                summary["benchmark"] = True
            summary["skip"] = True
            return summary
        if self.infra.key_expired(t) and state in ("running", "maturing"):
            led.set_state(MODEL, "closing", "key_expired")
            state = "closing"

        for pos in led.open_positions(MODEL):
            # Stops/targets/hold are never dry and never depend on Marin.
            if self.infra.evaluate_position(pos, t, dry=False):
                summary["exits"] = summary.get("exits", 0) + 1

        marks: Dict[str, float] = {}
        for coin in COINS:
            metric = metrics.get(coin) or {}
            if metric.get("mid") is not None:
                marks[coin] = float(metric["mid"])
            else:
                row = self.infra.freshest_mid(coin, t)
                if row and row.get("mid") is not None:
                    marks[coin] = float(row["mid"])
        nav, realized, unrealized = led.nav_now(MODEL, marks)
        led.record_nav(t, MODEL, nav, realized, unrealized,
                       len(led.closed_trades(MODEL)))
        summary["nav"] = round(nav, 4)

        if state == "running":
            first = led.get_state(MODEL).get("first_trade_ts_ms")
            if first and t - int(first) >= MATURITY_MS:
                led.set_state(MODEL, "maturing", "maturity_90d")
                state = "maturing"
                summary["maturing"] = True

        if state in ("running", "maturing"):
            cause = led.evaluate_kills(MODEL, nav)
            if cause is not None:
                led.set_state(MODEL, "closing", cause)
                state = "closing"
                summary["kill"] = cause

        if state == "closing":
            remaining = self.infra.close_out_positions(
                MODEL, t, led.get_state(MODEL)["cause"] or "kill")
            if remaining == 0:
                key_out = (led.get_state(MODEL)["cause"] or "").startswith("key_expired")
                final = "inconclusive" if key_out else "closed"
                verdict = "INCONCLUSIVO" if key_out else "KILL"
                led.set_state(MODEL, final, led.get_state(MODEL)["cause"], verdict=verdict)
                state = final
                summary["terminal"] = final
                summary["verdict"] = verdict
            else:
                summary["closing_remaining"] = remaining

        if state == "maturing" and not led.open_positions(MODEL):
            result = self._run_benchmark()
            if result is None:
                summary["benchmark_pending"] = True
                summary["state_out"] = state
                return summary
            verdict = str(result.get("verdict") or "INCONCLUSIVO")
            self.store.meta_set("final_benchmark",
                                json.dumps(result, ensure_ascii=False, default=str))
            self.ledger.record_benchmark(MODEL, t, result)
            final = "inconclusive" if verdict == "INCONCLUSIVO" else "closed"
            led.set_state(MODEL, final, led.get_state(MODEL)["cause"], verdict=verdict)
            state = final
            summary["terminal"] = final
            summary["verdict"] = verdict

        if summary.get("verdict") == "KILL" or \
                (state in ("closed", "inconclusive") and summary.get("terminal")):
            self._ensure_benchmark_recorded(t)
        if self._ensure_window_benchmark(t):
            summary["benchmark"] = True
        summary["state_out"] = led.get_state(MODEL)["state"]
        return summary

    def run_watch_cycle(self, t_ms: Optional[int] = None) -> Dict[str, Any]:
        """One minute vigil. Never calls Marin."""
        t = int(t_ms if t_ms is not None else self._now_ms())
        try:
            metrics = self.collector.collect(t)
        except Exception as exc:  # noqa: BLE001 — collection failure never stops exits
            logger.error("M6 metric collection crashed: %s: %s", type(exc).__name__, exc)
            metrics = {}
        summary = self._advance_state_and_exits(t, metrics)
        day_cost = self.store.daily_cost_usd(self._day(t))
        events: List[int] = []
        for coin, metric in metrics.items():
            detector = self.store.evaluate_detector(coin, metric, t)
            if not detector.get("fired"):
                continue
            event_id = self.store.insert_event(
                t, coin, str(detector.get("cause") or "event"), metric,
                status="triggered", percentiles=detector.get("details"))
            gate = self.store.event_gate_cause(
                coin, t, day_cost, exclude_event_id=event_id)
            if gate is not None:
                self.store.update_event_status(event_id, "suppressed", cause=gate)
            else:
                self.event_queue.put(event_id)
                events.append(event_id)
        if events:
            summary["events"] = events
        return summary

    # -- decision execution -------------------------------------------------------

    def _day(self, ts_ms: int) -> str:
        return utc_day_from_ms(ts_ms)

    def _decision_key(self, kind: str, now: int, event: Optional[Dict[str, Any]]) -> str:
        if kind == "event" and event is not None:
            return f"event:{int(event['id'])}"
        cycle = (now // CYCLE_MS) * CYCLE_MS
        return f"regular:{cycle}"

    def _positions(self) -> Dict[str, Optional[Dict[str, Any]]]:
        return {coin: self.ledger.get_open_position(MODEL, coin) for coin in COINS}

    def _last_close_ts(self, coin: str) -> Optional[int]:
        row = self.ledger.connect().execute(
            "SELECT MAX(exit_ts_ms) m FROM lf_trades WHERE model='M6' AND symbol=?",
            (coin,)).fetchone()
        return int(row["m"]) if row is not None and row["m"] is not None else None

    def _entries_today(self, coin: str, now: int) -> int:
        day_start = int(now - (now % 86_400_000))
        row = self.ledger.connect().execute(
            "SELECT COUNT(*) n FROM lf_positions WHERE model='M6' AND symbol=?"
            " AND entry_ts_ms>=? AND entry_ts_ms<?",
            (coin, day_start, day_start + 86_400_000)).fetchone()
        return int(row["n"] or 0)

    def _fetch_execution_mids(self, ts_ms: int) -> Tuple[Dict[str, float], Optional[str], int]:
        """Return prices, error and the response instant before SQLite logging."""
        received_ms = None
        try:
            payload, wire_bytes = self.hl_client.fetch_all_mids()
            received_ms = int(self._now_ms())
            self.store.record_hl_request(ts_ms, "allMids", None, "ok",
                                         wire_bytes, ALLMIDS_WEIGHT)
        except Exception as exc:  # noqa: BLE001
            if received_ms is None:
                received_ms = int(self._now_ms())
            self.store.record_hl_request(ts_ms, "allMids", None, "error",
                                         0, ALLMIDS_WEIGHT, type(exc).__name__)
            return {}, type(exc).__name__, received_ms
        if not isinstance(payload, dict):
            return {}, "payload_not_dict", received_ms
        out: Dict[str, float] = {}
        for coin in COINS:
            try:
                out[coin] = float(payload[coin])
            except (KeyError, TypeError, ValueError):
                continue
        return out, None, received_ms

    def _opening_block_cause(self, coin: str, now: int, dry: bool,
                             decision_late: bool) -> Optional[str]:
        if dry:
            return "dry_gate"
        if decision_late:
            return "decision_late"
        state = self.ledger.get_state(MODEL)["state"]
        if state != "running":
            return f"state_{state}"
        if not entries_open(self.start_path, now):
            return "window_end"
        last_close = self._last_close_ts(coin)
        if last_close is not None and now - last_close < CLOSE_COOLDOWN_MS:
            return "cooldown_after_close"
        if self._entries_today(coin, now) >= MAX_ENTRIES_PER_COIN_DAY:
            return "max_daily_entries"
        return None

    def _execute_actions(self, final_actions: Dict[str, Dict[str, Any]],
                         now: int, data_ts_ms: Optional[int], dry: bool) -> Dict[str, Dict[str, Any]]:
        # Refresh positions after the LLM latency: a stop may have closed the
        # position while the call was in flight.
        positions = self._positions()
        actionable = any(
            (positions.get(coin) is not None and final_actions[coin]["action"] == "close")
            or (positions.get(coin) is None and final_actions[coin]["action"] in ("long", "short"))
            for coin in COINS)
        mids: Dict[str, float] = {}
        mid_error: Optional[str] = None
        if actionable:
            mids, mid_error, now = self._fetch_execution_mids(now)
        execution: Dict[str, Dict[str, Any]] = {}
        decision_late = (data_ts_ms is None
                         or int(now) - int(data_ts_ms) > DECISION_LATE_MS)
        for coin in COINS:
            item = final_actions[coin]
            action = item["action"]
            pos = positions.get(coin)
            result: Dict[str, Any] = {"action": action, "status": "none"}
            if action == "close" and pos is not None:
                # deterministic exits own the tape first: scan closed candles
                # up to this exact instant — a stop/target already touched in
                # a closed candle prevails over the agent's close
                scan_closed = False
                try:
                    scan_closed = bool(self.infra.evaluate_position(dict(pos), now, dry=False))
                    if not scan_closed:
                        # The scan writes lifetime gap counters to the ledger.
                        # Never substitute a different position for this close.
                        current = self.ledger.get_open_position(MODEL, coin)
                        if current is not None and current["id"] == pos["id"]:
                            pos = current
                except Exception as exc:  # noqa: BLE001 — scan failure never blocks the close
                    logger.error("M6 pre-close exit scan failed for %s: %s: %s",
                                 coin, type(exc).__name__, exc)
                if scan_closed:
                    trade = self.ledger.connect().execute(
                        "SELECT exit_reason, exit_price, exit_ts_ms FROM lf_trades"
                        " WHERE position_id=? ORDER BY id DESC LIMIT 1",
                        (int(pos["id"]),)).fetchone()
                    result.update(status="scan_closed",
                                  exit_reason=(trade["exit_reason"] if trade else None),
                                  exit_price=(trade["exit_price"] if trade else None),
                                  exit_ts_ms=(trade["exit_ts_ms"] if trade else None))
                    execution[coin] = result
                    continue
                mid = mids.get(coin)
                if mid is None or mid <= 0:
                    result.update(status="mid_unavailable", error=mid_error or "missing_coin_mid")
                else:
                    fill = exit_fill_price(float(mid), str(pos["side"]))
                    funding, events = self.infra.accrue_funding(pos, now)
                    trade_id = self.ledger.close_position(
                        pos, now, fill, "agent", funding, events,
                        int(pos.get("missing_candles") or 0), dry=False,
                        data_gap_min=int(pos.get("max_gap_min") or 0),
                        detail={"agent_reason": item.get("reason"),
                                "execution_mid": mid,
                                "decision_data_ts_ms": data_ts_ms})
                    if trade_id is not None:
                        result.update(status="closed", trade_id=trade_id,
                                      mid=mid, exit_price=fill)
                    else:
                        result.update(status="already_closed")
            elif action in ("long", "short") and pos is None:
                block = self._opening_block_cause(coin, now, dry, decision_late)
                if block is not None:
                    result.update(status="blocked", cause=block)
                else:
                    mid = mids.get(coin)
                    if mid is None or mid <= 0:
                        result.update(status="blocked", cause="mid_unavailable",
                                      error=mid_error or "missing_coin_mid")
                    else:
                        pos_id = self.ledger.open_position(
                            MODEL, coin, action, now, float(mid),
                            agent_version=self.agent_version,
                            sl_pct=M6_SL_PCT, tp_pct=M6_TP_PCT,
                            hold_hours=M6_HOLD_HOURS)
                        if pos_id is None:
                            result.update(status="blocked", cause="position_exists")
                        else:
                            st = self.ledger.get_state(MODEL)
                            if not st.get("first_trade_ts_ms"):
                                self.ledger.set_state(MODEL, st["state"], st.get("cause"),
                                                      first_trade_ts_ms=now)
                            result.update(status="opened", position_id=pos_id,
                                          mid=mid, side=action)
            execution[coin] = result
        execution["_meta"] = {
            "decision_late": decision_late,
            "data_ts_ms": data_ts_ms,
            "execution_ts_ms": now,
            "mid_error": mid_error,
            "allmids_called": bool(actionable),
        }
        return execution

    def _record_lf_decisions(self, ts: int, dry: bool,
                             final_actions: Dict[str, Dict[str, Any]],
                             execution: Dict[str, Dict[str, Any]],
                             decision_status: str, cause: Optional[str]) -> None:
        for coin in COINS:
            item = final_actions[coin]
            ex = execution.get(coin, {})
            detail = {
                "agent_reason": item.get("reason"),
                "agent_confidence": item.get("confidence"),
                "model_action": item.get("model_action"),
                "watching_for": item.get("watching_for"),
                "invalidation": item.get("invalidation"),
                "validation_causes": item.get("validation_causes"),
                "execution": ex,
            }
            if decision_status != "decided":
                self.ledger.record_decision(
                    ts, MODEL, coin, "not_decided", dry=dry, cause=cause,
                    detail=detail, agent_version=self.agent_version)
                continue
            action = item["action"]
            row_cause: Optional[str] = None
            if action in ("long", "short"):
                if ex.get("status") == "opened":
                    decision = action
                elif dry and ex.get("cause") == "dry_gate":
                    decision = action
                    row_cause = "dry_gate"
                else:
                    decision = "no_entry"
                    row_cause = ex.get("cause") or "not_opened"
            elif action == "close":
                decision = "close"
                if ex.get("status") not in ("closed", "already_closed"):
                    row_cause = ex.get("cause") or ex.get("status")
            elif action == "hold":
                decision = "hold"
            else:
                decision = "no_entry"
                vc = item.get("validation_causes") or []
                row_cause = ";".join(vc) if vc else "agent_wait"
            self.ledger.record_decision(
                ts, MODEL, coin, decision, dry=dry, cause=row_cause,
                detail=detail, agent_version=self.agent_version)

    def _record_decision_row(self, *, ts: int, kind: str, key: str, day: str,
                             assembled, final_actions, decision_status: str,
                             cause: Optional[str], cost_usd: float,
                             call_attempted: int, event: Optional[Dict[str, Any]],
                             raw_response: Optional[Dict[str, Any]],
                             reasoning: Optional[str], tokens_in: Optional[int],
                             tokens_out: Optional[int], latency_ms: Optional[int],
                             execution: Dict[str, Any], empty_retry: int) -> int:
        return self.store.insert_decision(
            ts_ms=ts, kind=kind, decision_key=key, day=day,
            event_id=int(event["id"]) if event is not None else None,
            agent_version=self.agent_version, input_hash=assembled.input_hash,
            input_payload=assembled.payload, raw_response=raw_response,
            prompt_sha256=self.prompt_sha256, model=DEFAULT_MODEL,
            params=FIXED_PARAMS, reasoning=reasoning,
            tokens_in=tokens_in, tokens_out=tokens_out, cost_usd=cost_usd,
            latency_ms=latency_ms, final_actions=final_actions,
            decision_status=decision_status, cause=cause,
            data_ts_ms=assembled.data_ts_ms, execution=execution,
            empty_retry=empty_retry, call_attempted=call_attempted)

    def run_decision(self, *, kind: str = "regular",
                     event: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Run one regular or event decision. One call, no transport retry;
        a well-formed empty answer gets exactly one reasoning-off retry."""
        now = int(self._now_ms())
        key = self._decision_key(kind, now, event)
        existing = self.store.decision_by_key(key)
        if existing is not None:
            return {"status": "existing", "decision_status": existing["decision_status"],
                    "cause": existing["cause"], "decision_key": key,
                    "execution": json.loads(existing["execution_json"] or "{}")}
        positions = self._positions()
        day = self._day(now)
        day_cost = self.store.daily_cost_usd(day)
        dry = self.dry(now)
        final_actions = _fallback_actions(positions)
        execution: Dict[str, Dict[str, Any]] = {coin: {"action": "wait", "status": "none"}
                                                for coin in COINS}
        decision_status = "not_decided"
        cause: Optional[str] = None
        cost_usd = 0.0
        tokens_in: Optional[int] = None
        tokens_out: Optional[int] = None
        raw_response: Optional[Dict[str, Any]] = None
        reasoning: Optional[str] = None
        latency_ms: Optional[int] = None
        call_attempted = 0
        empty_retry = 0

        if day_cost >= DAILY_COST_CAP_USD:
            cause = "cost_cap"
        elif kind == "event" and event is not None:
            # a queued event is never suppressed by a LATER event: the
            # cooldown reference window closes at the event's own fire time
            gate = self.store.event_gate_cause(
                str(event["coin"]), now, day_cost,
                exclude_event_id=int(event["id"]),
                as_of_ms=int(event["ts_ms"]))
            if gate is not None:
                self.store.update_event_status(int(event["id"]), "suppressed", cause=gate)
                return {"status": "suppressed", "decision_status": "not_called",
                        "cause": gate, "event_id": int(event["id"]),
                        "execution": execution}

        # Emenda 2.B: flow + hl_stops are fetched fresh only when the event
        # decision will actually be attempted — suppressed or cost-capped
        # events never burn LF budget. A collector failure never blocks the
        # decision; the sources simply go missing.
        event_context: Optional[Dict[str, Any]] = None
        if (cause is None and kind == "event" and event is not None
                and self.lf_collector is not None):
            try:
                event_context = self.lf_collector.fetch_event_context(
                    str(event["coin"]), now)
            except Exception as exc:  # noqa: BLE001 — evidence failure never stops trading
                logger.error("M6 lf event-context fetch crashed: %s: %s",
                             type(exc).__name__, exc)
                event_context = None

        assembled = assemble_m6_input(
            self.store, self.ledger, self.recorder_db, now, kind=kind, event=event,
            bot_db=self.bot_db, event_context=event_context)

        if cause is None:
            messages = [
                {"role": "system", "content": self.prompt_text},
                {"role": "user", "content": canonical_json(assembled.payload)},
            ]
            started = time.perf_counter()
            answer = None
            first_empty_usage: Optional[Dict[str, Any]] = None
            try:
                call_attempted = 1
                answer = self.marin.chat_completion(
                    messages, model=DEFAULT_MODEL,
                    temperature=float(FIXED_PARAMS["temperature"]),
                    max_tokens=int(FIXED_PARAMS["max_tokens"]),
                    response_format=RESPONSE_FORMAT)
            except MarinEmptyResponseError as exc:
                first_empty_usage = exc.usage
                etin, etout = _usage_tokens(exc.usage)
                cost_usd += compute_cost_usd(etin, etout)
                empty_retry = 1
                # The empty answer already spent money. Re-check the daily cap
                # before paying for the reasoning-off retry.
                if day_cost + cost_usd >= DAILY_COST_CAP_USD:
                    cause = "cost_cap_after_empty_response"
                else:
                    try:
                        answer = self.marin.chat_completion(
                            messages, model=DEFAULT_MODEL,
                            temperature=float(FIXED_PARAMS["temperature"]),
                            max_tokens=int(RETRY_PARAMS["max_tokens"]),
                            response_format=RESPONSE_FORMAT,
                            extra_body=RETRY_PARAMS["extra_body"])
                    except Exception as retry_exc:  # noqa: BLE001
                        cause = marin_failure_cause(retry_exc)
                        if isinstance(retry_exc, MarinEmptyResponseError):
                            rtin, rtout = _usage_tokens(retry_exc.usage)
                            cost_usd += compute_cost_usd(rtin, rtout)
            except Exception as exc:  # noqa: BLE001 — Marin failure is evidence, not a crash
                cause = marin_failure_cause(exc)
            latency_ms = int((time.perf_counter() - started) * 1000)
            if answer is not None:
                if answer.model != DEFAULT_MODEL:
                    cause = f"model_mismatch:{answer.model}"
                else:
                    tin, tout = _usage_tokens(answer.usage)
                    cost_usd += compute_cost_usd(tin, tout)
                    if first_empty_usage is not None:
                        etin, etout = _usage_tokens(first_empty_usage)
                        tokens_in = etin + tin
                        tokens_out = etout + tout
                    else:
                        tokens_in, tokens_out = tin, tout
                    raw_response = answer.raw
                    reasoning = answer.reasoning
                    final_actions, validation_causes = validate_m6_output(
                        answer.content, positions)
                    if validation_causes:
                        cause = ";".join(validation_causes)
                    decision_status = "decided"
                    execution_now = int(self._now_ms())
                    execution = self._execute_actions(
                        final_actions, execution_now, assembled.data_ts_ms, dry)
            elif cause is None:
                cause = "empty_response"

        decision_id = self._record_decision_row(
            ts=now, kind=kind, key=key, day=day, assembled=assembled,
            final_actions=final_actions, decision_status=decision_status,
            cause=cause, cost_usd=cost_usd, call_attempted=call_attempted,
            event=event, raw_response=raw_response, reasoning=reasoning,
            tokens_in=tokens_in, tokens_out=tokens_out, latency_ms=latency_ms,
            execution=execution, empty_retry=empty_retry)
        self._record_lf_decisions(now, dry, final_actions, execution,
                                  decision_status, cause)
        if decision_status == "decided":
            for coin in COINS:
                item = final_actions[coin]
                if item.get("watching_for") or item.get("invalidation"):
                    self.store.memory_set(coin, item.get("watching_for"),
                                          item.get("invalidation"), now)
        if kind == "event" and event is not None:
            self.store.update_event_status(
                int(event["id"]), "called", cause=None, decision_id=decision_id)
        out = {"status": "written", "decision_key": key, "decision_id": decision_id,
               "decision_status": decision_status, "cause": cause,
               "cost_usd": cost_usd, "tokens_in": tokens_in,
               "tokens_out": tokens_out, "execution": execution}
        if kind == "regular":
            self.process_event_queue()
        return out

    def process_event_queue(self) -> List[Dict[str, Any]]:
        """Evaluate queued events after the current call, one at a time."""
        results: List[Dict[str, Any]] = []
        while True:
            try:
                event_id = int(self.event_queue.get_nowait())
            except queue_mod.Empty:
                break
            event = self.store.get_event(event_id)
            if event is None or event.get("status") != "triggered":
                continue
            now = int(self._now_ms())
            if now - int(event["ts_ms"]) > EVENT_ACTIVE_MS:
                self.store.update_event_status(event_id, "expired", cause="event_expired")
                continue
            results.append(self.run_decision(kind="event", event=event))
        return results
