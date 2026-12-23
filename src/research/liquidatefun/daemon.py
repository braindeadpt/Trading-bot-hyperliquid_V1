"""Liquidate.Fun paper daemon — orchestrates M1–M4 over recorded data.

Reads recorder.db + bot.db in SQLite ``mode=ro`` (never writes them),
writes only paper.db through the PaperLedger. Zero orders, zero exchange
calls — the allMids rows it consumes were recorded by the recorder.

Cycle contract (frozen prereg §2/§3/§4):
- 5-min cycles aligned to the wall clock. M1/M2 evaluate every cycle;
  M3 evaluates once per hour at the first 5-min cycle strictly after the
  UTC hour (minute :05) — the only reading consistent with the frozen
  carry freshness rule ("max 10 min after the hourly collection"): at the
  :00 cycle the new hour's carry has not been collected yet, so M3 would
  never decide at :00 BY CONSTRUCTION. Owner-visible interpretation,
  documented in the phase report.
- No look-ahead: rows enter a decision only when ``ts_fetch_ms <= t``
  (they existed at t) and candles only when the minute is fully closed.
- Freshness per source exactly §2 for M1–M3: hl_orders 30 min, snapshot
  15 min, carry 10 min since collection, mid 60 s — ages measured at
  decision time; rows with ok=0 (alerts/missing/degraded) never decide.
  M4's input package applies the owner-approved 70-minute carry amendment
  in agent_input.py, while M3 keeps the 10-minute rule here.
- GATE: without a valid data/liquidatefun/experiment_start.json the
  experiment runs dry — decisions recorded, positions never open. The
  90-day clock starts at the first non-dry valid trade.
- Kill: criteria evaluated every cycle; on fire the model goes
  ``closing``, positions close at the next valid mid, then ``closed``.
  Key expiry (health access_until) → ``inconclusive``, never PASS/FAIL.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .models import (
    COINS,
    EXPERIMENT_START_PATH,
    FRESHNESS_CARRY_MS,
    FRESHNESS_HL_ORDERS_MS,
    FRESHNESS_MID_MS,
    FRESHNESS_SNAPSHOT_MS,
    M3_MIN_OTHER_VENUES,
    MODELS,
    THETAS_PATH,
    decide_m1,
    decide_m2,
    decide_m3,
    entries_open,
    experiment_started,
    experiment_window_end_ms,
    load_thetas,
    theta_for,
)
from .paper import (
    MATURITY_MS,
    MINUTE_MS,
    MIN_N_INDEP_CONCLUSIVE,
    PaperLedger,
    canonical_candle_rows,
    exit_fill_price,
    first_scan_minute,
    funding_boundaries,
    scan_exit,
)
from .signals import s1_order_imbalance, s2_liquidation_imbalance

logger = logging.getLogger(__name__)

CYCLE_MS = 5 * MINUTE_MS
# Evaluation instant inside each 5-min slot B. The recorder polls every 30 s
# and writes the allMids row seconds AFTER B (B+19 s observed in production),
# so an evaluation at t=B can only see the previous period's mid (~5 min old)
# and the frozen 60 s rule rejects every entry. Same slack as the M4 runner.
EVAL_OFFSET_MS = 45_000


def next_eval_ms(after_ms: int) -> int:
    """First evaluation instant (slot + EVAL_OFFSET_MS) strictly after *after_ms*."""
    slot = (int(after_ms) - EVAL_OFFSET_MS) // CYCLE_MS + 1
    return slot * CYCLE_MS + EVAL_OFFSET_MS
AGENT_DECISION_PERIOD_MS = 15 * MINUTE_MS
DEFAULT_RECORDER_DB = Path("data/liquidatefun/recorder.db")
DEFAULT_BOT_DB = Path("data/live/bot.db")


def _ro_connect(path: Path) -> Optional[sqlite3.Connection]:
    """Read-only SQLite connection — never creates, never writes."""
    if not Path(path).exists():
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error as exc:
        logger.warning("ro connect failed for %s: %s", path, type(exc).__name__)
        return None


def _parse_iso_ms(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    try:
        t = text.strip()
        if t.endswith("Z"):
            t = t[:-1] + "+00:00"
        parsed = datetime.fromisoformat(t)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)
    except Exception:
        return None


class PaperDaemon:
    """One paper-evaluation process. All time injectable for tests."""

    def __init__(
        self,
        ledger: PaperLedger,
        recorder_db: Path = DEFAULT_RECORDER_DB,
        bot_db: Path = DEFAULT_BOT_DB,
        thetas_path: Path = THETAS_PATH,
        start_path: Path = EXPERIMENT_START_PATH,
        coins: tuple = COINS,
        models: tuple = MODELS,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        sleep_s: Callable[[float], None] = time.sleep,
    ) -> None:
        self.ledger = ledger
        self.recorder_db = Path(recorder_db)
        self.bot_db = Path(bot_db)
        self.thetas_path = Path(thetas_path)
        self.start_path = Path(start_path)
        self.coins = tuple(coins)
        self.models = tuple(models)
        self._now_ms = now_ms
        self._sleep = sleep_s
        self._rec: Optional[sqlite3.Connection] = None
        self._bot: Optional[sqlite3.Connection] = None

    # -- ro connections ---------------------------------------------------------

    def rec(self) -> Optional[sqlite3.Connection]:
        if self._rec is None:
            self._rec = _ro_connect(self.recorder_db)
        return self._rec

    def bot(self) -> Optional[sqlite3.Connection]:
        if self._bot is None:
            self._bot = _ro_connect(self.bot_db)
        return self._bot

    def close(self) -> None:
        for con in (self._rec, self._bot):
            if con is not None:
                con.close()
        self._rec = self._bot = None

    # -- recorder reads ------------------------------------------------------------

    def _freshest(self, table: str, coin: str, t_ms: int) -> Optional[Dict[str, Any]]:
        """Newest ok row for coin existing at or before t — never forward."""
        con = self.rec()
        if con is None:
            return None
        try:
            row = con.execute(
                f"SELECT * FROM {table} WHERE coin=? AND ok=1 AND ts_fetch_ms<=?"
                f" ORDER BY ts_fetch_ms DESC LIMIT 1", (coin, t_ms)).fetchone()
            return dict(row) if row else None
        except sqlite3.Error:
            return None

    @staticmethod
    def _age_ms(row: Dict[str, Any], t_ms: int) -> int:
        """Data age at decision time — as_of when parseable, else fetch time."""
        as_of_ms = _parse_iso_ms(row.get("as_of"))
        ref = as_of_ms if as_of_ms is not None else int(row["ts_fetch_ms"])
        return max(0, t_ms - ref)

    def freshest_mid(self, coin: str, t_ms: int) -> Optional[Dict[str, Any]]:
        con = self.rec()
        if con is None:
            return None
        try:
            row = con.execute(
                "SELECT * FROM hl_mids WHERE coin=? AND ok=1 AND ts_fetch_ms<=?"
                " ORDER BY ts_fetch_ms DESC LIMIT 1", (coin, t_ms)).fetchone()
            return dict(row) if row else None
        except sqlite3.Error:
            return None

    def fresh_mid_price(self, coin: str, t_ms: int) -> Tuple[Optional[float], Optional[str]]:
        """(mid, None) when fresh — else (None, cause). 60 s, frozen §2."""
        row = self.freshest_mid(coin, t_ms)
        if row is None or row.get("mid") is None:
            return None, "mid_missing"
        if t_ms - int(row["ts_fetch_ms"]) > FRESHNESS_MID_MS:
            return None, "mid_stale"
        return float(row["mid"]), None

    def latest_access_until(self) -> Optional[str]:
        con = self.rec()
        if con is None:
            return None
        try:
            row = con.execute(
                "SELECT access_until FROM health_cycles"
                " WHERE access_until IS NOT NULL ORDER BY ts_fetch_ms DESC LIMIT 1"
            ).fetchone()
            return str(row["access_until"]) if row else None
        except sqlite3.Error:
            return None

    def key_expired(self, t_ms: int) -> bool:
        end_ms = experiment_window_end_ms(self.start_path)
        if end_ms is not None and int(t_ms) >= end_ms:
            return False
        raw = self.latest_access_until()
        if not raw:
            return False  # unknown is not expired — absence of evidence
        ms = _parse_iso_ms(raw.strip()[:10] + "T00:00:00Z")
        if ms is None:
            return False
        return t_ms >= ms

    def funding_rate_pct_h(self, coin: str, boundary_ms: int) -> Tuple[Optional[float], Optional[int]]:
        """HL hourly funding rate in pct applying at a UTC hour boundary:
        the freshest ok carry row existing at or before the boundary.
        Hourly = hl_rate_8h_pct / 8 — linear normalization verified exact
        against the probe (HL native rate_pct 0,00125/h × 8 = 0,01/8h).
        Returns (rate_pct_h, carry_ts_fetch_ms) — (None, None) when no row."""
        con = self.rec()
        if con is None:
            return None, None
        try:
            row = con.execute(
                "SELECT ts_fetch_ms, hl_rate_8h_pct FROM carry_cycles"
                " WHERE coin=? AND ok=1 AND hl_rate_8h_pct IS NOT NULL"
                " AND ts_fetch_ms<=? ORDER BY ts_fetch_ms DESC LIMIT 1",
                (coin, boundary_ms)).fetchone()
            if not row:
                return None, None
            return float(row["hl_rate_8h_pct"]) / 8.0, int(row["ts_fetch_ms"])
        except sqlite3.Error:
            return None, None

    # -- bot.db candles -------------------------------------------------------------

    def candles_1m(self, symbol: str, from_ms: int, to_ms: int) -> List[Tuple[int, float, float, float]]:
        """Closed-minute candles from the bot's own recording, ascending."""
        con = self.bot()
        if con is None:
            return []
        try:
            rows = con.execute(
                "SELECT timestamp_ms, high, low, close FROM candles_1m"
                " WHERE symbol=? AND timestamp_ms>=? AND timestamp_ms<?"
                " ORDER BY timestamp_ms", (symbol, from_ms, to_ms)).fetchall()
            return canonical_candle_rows(rows)
        except sqlite3.Error as exc:
            logger.warning("candles read failed for %s: %s", symbol, type(exc).__name__)
            return []

    # -- funding accrual ---------------------------------------------------------------

    def accrue_funding(self, pos: Dict[str, Any], right_ts_ms: int) -> Tuple[float, List[Dict[str, Any]]]:
        """Funding owed up to *right_ts_ms* (exit or now). Append-only:
        boundaries already in the position's event list are not reapplied.
        Positive funding_usd = cost to the position; long pays positive rates."""
        try:
            events = list(json.loads(pos.get("funding_events_json") or "[]"))
        except Exception:
            events = []
        done = {int(e["boundary_ms"]) for e in events if "boundary_ms" in e}
        funding = float(pos.get("funding_usd") or 0.0)
        for boundary in funding_boundaries(int(pos["entry_ts_ms"]), right_ts_ms):
            if boundary in done:
                continue
            rate, carry_ts = self.funding_rate_pct_h(pos["symbol"], boundary)
            if rate is None:
                events.append({"boundary_ms": boundary, "rate_pct_h": None,
                               "cause": "no_carry_row"})
                continue
            # sign: long pays positive funding (cost +); short receives (cost −)
            sign = 1.0 if pos["side"] == "long" else -1.0
            amount = sign * float(pos["notional_usd"]) * rate / 100.0
            funding += amount
            events.append({"boundary_ms": boundary, "rate_pct_h": rate,
                           "carry_ts_ms": carry_ts, "amount_usd": amount})
        return funding, events

    # -- exits ---------------------------------------------------------------------------

    def evaluate_position(self, pos: Dict[str, Any], t_ms: int,
                          dry: bool = False) -> bool:
        """Scan one open position for exit; accrue funding either way.
        Returns True when the position closed this cycle."""
        first_minute = first_scan_minute(int(pos["entry_ts_ms"]))
        candles = self.candles_1m(pos["symbol"], first_minute, t_ms + MINUTE_MS)
        event, missing, max_gap = scan_exit(pos, candles, t_ms)
        right_ts = event.ts_ms + MINUTE_MS if event else t_ms
        funding, events = self.accrue_funding(pos, right_ts)
        # the scan re-walks the whole window from entry every cycle — the
        # totals it returns ARE the lifetime values (no accumulation, or the
        # same hole would count once per cycle)
        if event is None:
            self.ledger.update_position_carry(
                pos["id"], funding, events, t_ms, missing, max_gap)
            return False
        detail = {
            "scanned_minutes": event.scanned_minutes,
            "funding_rule": "HL hourly = hl_rate_8h_pct/8 at each UTC hour"
                            " boundary crossed open (entry < H <= exit);"
                            " long pays positive; freshest carry row with"
                            " ts_fetch <= boundary",
            "funding_events": events,
        }
        self.ledger.close_position(
            pos, event.ts_ms + MINUTE_MS, event.price, event.reason,
            funding, events, missing, dry=dry, data_gap_min=max_gap,
            detail=detail)
        return True

    # -- entries ---------------------------------------------------------------------------

    def _assemble_signal(self, model: str, coin: str, t_ms: int
                         ) -> Tuple[Optional[float], Optional[str], Dict[str, Any]]:
        """(signal, cause, detail) — cause None means data fresh & complete."""
        detail: Dict[str, Any] = {}
        if model == "M1":
            ho = self._freshest("hl_orders_cycles", coin, t_ms)
            if ho is None:
                return None, "no_hl_orders_row", detail
            if self._age_ms(ho, t_ms) > FRESHNESS_HL_ORDERS_MS:
                return None, "stale_hl_orders", detail
            snap = self._freshest("snapshot_cycles", coin, t_ms)
            if snap is None:
                return None, "no_snapshot_row", detail
            if self._age_ms(snap, t_ms) > FRESHNESS_SNAPSHOT_MS:
                return None, "stale_snapshot", detail
            s1 = s1_order_imbalance(ho.get("buy_triggers_usd"),
                                    ho.get("sell_triggers_usd"),
                                    snap.get("oi_hl_usd"))
            detail.update(hl_orders_ts=ho["ts_fetch_ms"], snapshot_ts=snap["ts_fetch_ms"],
                          oi_hl_usd=snap.get("oi_hl_usd"))
            if s1 is None:
                return None, "missing_fields", detail
            return s1, None, detail
        if model == "M2":
            snap = self._freshest("snapshot_cycles", coin, t_ms)
            if snap is None:
                return None, "no_snapshot_row", detail
            if self._age_ms(snap, t_ms) > FRESHNESS_SNAPSHOT_MS:
                return None, "stale_snapshot", detail
            s2 = s2_liquidation_imbalance(snap.get("long_liq_1h_usd"),
                                          snap.get("short_liq_1h_usd"),
                                          snap.get("oi_all_usd"))
            detail.update(snapshot_ts=snap["ts_fetch_ms"])
            if s2 is None:
                return None, "missing_fields", detail
            return s2, None, detail
        # M3
        carry = self._freshest("carry_cycles", coin, t_ms)
        if carry is None:
            return None, "no_carry_row", detail
        if t_ms - int(carry["ts_fetch_ms"]) > FRESHNESS_CARRY_MS:
            return None, "stale_carry", detail
        hl_rate = carry.get("hl_rate_8h_pct")
        med = carry.get("median_others_8h_pct")
        n_venues = int(carry.get("n_venues") or 0)
        n_excluded = int(carry.get("n_excluded") or 0)
        # other venues in the median = total − HL − null-excluded (how the
        # S3 builder counts; when HL is absent the value is None anyway)
        n_others = max(0, n_venues - 1 - n_excluded)
        detail.update(carry_ts=carry["ts_fetch_ms"], n_others_in_median=n_others)
        if hl_rate is None or med is None:
            return None, "missing_fields", detail
        if n_others < M3_MIN_OTHER_VENUES:
            return None, "insufficient_venues", detail
        return float(hl_rate) - float(med), None, detail

    def _assemble_m4_decision(self, coin: str, cycle_ts_ms: int
                              ) -> Tuple[Optional[float], Optional[str], Dict[str, Any]]:
        """Latest fixed-cycle M4 LLM decision for coin, read from paper.db.

        Entry evaluation happens only on the decision's own 15-minute cycle;
        reusing an older row would silently turn one LLM decision into repeated
        entries after an exit, which the frozen design does not allow.
        """
        detail: Dict[str, Any] = {}
        try:
            row = self.ledger.connect().execute(
                "SELECT * FROM lf_agent_decisions WHERE cycle_ts_ms<=?"
                " ORDER BY cycle_ts_ms DESC LIMIT 1", (int(cycle_ts_ms),)).fetchone()
        except sqlite3.Error:
            row = None
        if row is None:
            return None, "no_agent_decision", detail
        detail["agent_version"] = row["agent_version"]
        detail["agent_cycle_ts_ms"] = int(row["cycle_ts_ms"])
        detail["input_hash"] = row["input_hash"]
        if int(row["cycle_ts_ms"]) != int(cycle_ts_ms):
            return None, "stale_agent_decision", detail
        if row["decision_status"] != "decided":
            detail["agent_cause"] = row["cause"]
            return None, "agent_not_decided", detail
        try:
            actions = json.loads(row["final_actions_json"] or "{}")
        except Exception:
            return None, "invalid_agent_decision_payload", detail
        item = actions.get(coin) if isinstance(actions, dict) else None
        if not isinstance(item, dict):
            return None, "missing_agent_symbol", detail
        action = item.get("action")
        conf = item.get("confidence")
        detail.update(agent_action=action, agent_reason=item.get("reason"),
                      agent_confidence=conf,
                      agent_validation_cause=item.get("cause"))
        if action in ("long", "short"):
            detail["direction"] = action
        try:
            confidence = float(conf) if conf is not None else None
        except (TypeError, ValueError):
            confidence = None
        return confidence, None, detail

    def evaluate_entry(self, model: str, coin: str, t_ms: int,
                       thetas, dry: bool,
                       agent_cycle_ts_ms: Optional[int] = None,
                       m4_entries_enabled: bool = True,
                       entries_allowed: bool = True) -> None:
        """One model+coin decision cycle — EVERY outcome is a lf_decisions row."""
        led = self.ledger
        # M3 evaluates once per hour at the :05 cycle only (see module docstring)
        if model == "M3" and (t_ms // CYCLE_MS) % 12 != 1:
            return  # not an evaluation cycle for M3 — nothing to record
        # M4 entries are keyed to the agent decision slot, while t_ms remains
        # the real evaluation instant used for mid freshness and fills. The
        # dedicated runner passes the slot explicitly; legacy exact-grid tests
        # derive it from t. A restarted/duplicate runner pass must not reuse
        # one LLM decision for another entry.
        m4_cycle: Optional[int] = None
        if model == "M4":
            if not m4_entries_enabled:
                return
            if agent_cycle_ts_ms is not None:
                m4_cycle = int(agent_cycle_ts_ms)
            elif int(t_ms) % AGENT_DECISION_PERIOD_MS == 0:
                m4_cycle = int(t_ms)
            else:
                return
        pos = led.get_open_position(model, coin)
        if model == "M4":
            assert m4_cycle is not None
            signal, cause, detail = self._assemble_m4_decision(coin, m4_cycle)
        else:
            signal, cause, detail = self._assemble_signal(model, coin, t_ms)
        theta = theta_for(thetas, model, coin) if model in ("M1", "M2") else None
        agent_version = detail.get("agent_version") if model == "M4" else None

        if cause is not None:
            led.record_decision(t_ms, model, coin, "not_decided", signal=signal,
                                theta=theta, dry=dry, cause=cause, detail=detail,
                                agent_version=agent_version)
            return

        if model == "M1":
            direction = decide_m1(signal, theta)
        elif model == "M2":
            direction = decide_m2(signal, theta)
        elif model == "M4":
            direction = detail.get("direction")
        else:
            direction = decide_m3(signal)

        if pos is not None:
            led.record_decision(t_ms, model, coin, "hold", signal=signal,
                                theta=theta, dry=dry, cause=None, detail=detail,
                                agent_version=agent_version)
            return
        if direction is None:
            cause_out = "no_signal"
            if model in ("M1", "M2") and theta is None:
                cause_out = "awaiting_calibration"
            if model == "M4" and detail.get("agent_action") == "wait":
                cause_out = "agent_wait"
            led.record_decision(t_ms, model, coin, "no_entry", signal=signal,
                                theta=theta, dry=dry, cause=cause_out, detail=detail,
                                agent_version=agent_version)
            return

        # direction triggers — entry requires a fresh recorded mid (§3)
        mid, mid_cause = self.fresh_mid_price(coin, t_ms)
        if mid is None:
            led.record_decision(t_ms, model, coin, "not_decided", signal=signal,
                                theta=theta, dry=dry, cause=mid_cause, detail=detail,
                                agent_version=agent_version)
            return
        detail["mid"] = mid
        detail["direction"] = direction
        if dry:
            led.record_decision(t_ms, model, coin, direction, signal=signal,
                                theta=theta, dry=True, cause="dry_gate", detail=detail,
                                agent_version=agent_version)
            return
        if not entries_allowed:
            # window_end passed — the direction is recorded for the trail but
            # no position opens; exits keep scanning in run_cycle regardless
            led.record_decision(t_ms, model, coin, direction, signal=signal,
                                theta=theta, dry=False, cause="window_end",
                                detail=detail, agent_version=agent_version)
            return
        pos_id = led.open_position(model, coin, direction, t_ms, mid,
                                    agent_version=agent_version)
        if pos_id is None:
            led.record_decision(t_ms, model, coin, "no_entry", signal=signal,
                                theta=theta, dry=dry, cause="position_exists",
                                detail=detail, agent_version=agent_version)
            return
        st = led.get_state(model)
        if not st.get("first_trade_ts_ms"):
            led.set_state(model, st["state"], st.get("cause"),
                          first_trade_ts_ms=t_ms)  # the 90-day clock starts here
        led.record_decision(t_ms, model, coin, direction, signal=signal,
                            theta=theta, dry=False, cause=None, detail=detail,
                            agent_version=agent_version)

    # -- kill / close-out ---------------------------------------------------------

    def close_out_positions(self, model: str, t_ms: int, reason: str) -> int:
        """Close every open position of the model at the next valid mid —
        positions without a fresh mid stay open for the next cycle.
        Returns how many remain open.

        §3 applies here like everywhere else: the fill is the mid adjusted
        by the fixed slippage AGAINST the position, plus the taker fee on
        the executed notional. The candle scan of this same cycle already
        ran before closeout (run_cycle ordering) — a position whose SL/TP
        touched in a closed minute is closed by the scan with that reason
        and never reaches this path."""
        remaining = 0
        for pos in self.ledger.open_positions(model):
            mid, cause = self.fresh_mid_price(pos["symbol"], t_ms)
            if mid is None:
                remaining += 1
                continue
            fill = exit_fill_price(mid, pos["side"])
            funding, events = self.accrue_funding(pos, t_ms)
            self.ledger.close_position(
                pos, t_ms, fill, f"closeout_{reason}", funding, events,
                int(pos.get("missing_candles") or 0),
                data_gap_min=int(pos.get("max_gap_min") or 0),
                detail={"closeout": reason, "mid": mid, "slippage_applied": True,
                        "funding_events": events})
        return remaining

    # -- end-of-window benchmark evidence ------------------------------------------

    def _ensure_window_benchmark(self, model: str, t_ms: int) -> bool:
        """Compute+persist the model's B1/B2 benchmark once after window_end
        when every book in this daemon process is flat. Returns True when a
        row was written.

        This records the statistical evidence without changing the existing
        state machine: terminal state transitions stay exactly where they are.
        A benchmark failure is logged and retried on a later cycle — it never
        breaks exit scanning or closeout.
        """
        end_ms = experiment_window_end_ms(self.start_path)
        if end_ms is None or int(t_ms) < end_ms:
            return False
        for other in self.models:
            if self.ledger.open_positions(other):
                return False
        if self.ledger.latest_benchmark(model) is not None:
            return False
        try:
            from .benchmark import run_model_benchmark
            result = run_model_benchmark(
                self.ledger, self.recorder_db, self.bot_db, model,
                start_path=self.start_path)
            self.ledger.record_benchmark(model, int(t_ms), result)
            logger.info("%s B1/B2 benchmark recorded: verdict=%s cause=%s",
                        model, result.get("verdict"), result.get("cause"))
            return True
        except Exception as exc:  # noqa: BLE001 — evidence failure never stops trading
            logger.error("%s benchmark crashed: %s: %s", model, type(exc).__name__, exc)
            return False

    # -- the cycle -------------------------------------------------------------------

    def run_cycle(self, t_ms: Optional[int] = None, *,
                  agent_cycle_ts_ms: Optional[int] = None,
                  m4_entries_enabled: bool = True) -> Dict[str, Any]:
        """One evaluation cycle at the real instant t (never floored): the
        recorder writes its rows seconds after each boundary, so the real now
        is both the anti-look-ahead and the freshness instant. The M4 runner
        additionally passes the stable agent slot id."""
        now = t_ms if t_ms is not None else self._now_ms()
        t = int(now)
        summary: Dict[str, Any] = {"ts_ms": t, "models": {}}
        started = experiment_started(self.start_path)
        dry = not started
        # owner directive 2026-12-19 — after window_end no NEW positions
        # open; the book keeps closing by the normal SL/TP/hold rules
        open_for_entries = entries_open(self.start_path, t)
        thetas = load_thetas(self.thetas_path)
        expired = self.key_expired(t)
        led = self.ledger

        for model in self.models:
            st = led.get_state(model)
            state = st["state"]
            msum: Dict[str, Any] = {"state_in": state}
            if state in ("closed", "inconclusive"):
                if self._ensure_window_benchmark(model, t):
                    msum["benchmark"] = True
                msum["skip"] = True
                summary["models"][model] = msum
                continue

            # expiry of the key — terminal INCONCLUSIVO, never PASS/FAIL
            if expired and state in ("running", "maturing"):
                led.set_state(model, "closing", "key_expired")
                state = "closing"

            # exits first — open positions scan every cycle
            for pos in led.open_positions(model):
                closed = self.evaluate_position(pos, t, dry=dry)
                if closed:
                    msum.setdefault("exits", 0)
                    msum["exits"] += 1

            # kill evaluation on the updated book (NAV marked at freshest mids)
            marks: Dict[str, float] = {}
            for coin in self.coins:
                row = self.freshest_mid(coin, t)
                if row and row.get("mid") is not None:
                    marks[coin] = float(row["mid"])
            nav, realized, unrealized = led.nav_now(model, marks)
            n_closed = len(led.closed_trades(model))
            led.record_nav(t, model, nav, realized, unrealized, n_closed)

            # §4 maturity — 90 days since the first valid trade: entries
            # stop here, open positions still finish by the normal rules
            # (the exits scan above keeps running every cycle)
            if state == "running":
                first = led.get_state(model).get("first_trade_ts_ms")
                if first and t - int(first) >= MATURITY_MS:
                    led.set_state(model, "maturing", "maturity_90d")
                    state = "maturing"
                    msum["maturing"] = True

            # kills are live in maturing too — a catastrophe in the last
            # open positions is a KILL, never a SEM_KILL
            if state in ("running", "maturing"):
                cause = led.evaluate_kills(model, nav)
                if cause is not None:
                    led.set_state(model, "closing", cause)
                    state = "closing"
                    msum["kill"] = cause

            if state == "closing":
                remaining = self.close_out_positions(
                    model, t, led.get_state(model)["cause"] or "kill")
                if remaining == 0:
                    key_out = (led.get_state(model)["cause"] or "").startswith("key_expired")
                    final = "inconclusive" if key_out else "closed"
                    verdict = "INCONCLUSIVO" if key_out else "KILL"
                    led.set_state(model, final, led.get_state(model)["cause"],
                                  verdict=verdict)
                    state = final
                    msum["terminal"] = final
                    msum["verdict"] = verdict
                else:
                    msum["closing_remaining"] = remaining

            # matured and flat → the terminal verdict, never PASS
            if state == "maturing" and not led.open_positions(model):
                verdict = led.maturity_verdict(model)
                final = "inconclusive" if verdict == "INCONCLUSIVO" else "closed"
                led.set_state(model, final, led.get_state(model)["cause"],
                              verdict=verdict)
                state = final
                msum["terminal"] = final
                msum["verdict"] = verdict

            # end-of-window statistical evidence — after the last open position
            # has closed by the normal rules, never before the book is flat
            if self._ensure_window_benchmark(model, t):
                msum["benchmark"] = True

            # entries only while running
            if state == "running":
                for coin in self.coins:
                    self.evaluate_entry(model, coin, t, thetas, dry,
                                        agent_cycle_ts_ms=agent_cycle_ts_ms,
                                        m4_entries_enabled=m4_entries_enabled,
                                        entries_allowed=open_for_entries)

            msum["state_out"] = led.get_state(model)["state"]
            msum["nav"] = round(nav, 4)
            summary["models"][model] = msum
        summary["dry"] = dry
        return summary

    # -- daemon loop --------------------------------------------------------------------

    def run_forever(self, stop_flag: Optional[Callable[[], bool]] = None) -> None:
        logger.info("liquidatefun paper daemon starting — db=%s", self.ledger.db_path)
        target = 0
        while not (stop_flag and stop_flag()):
            # wait FIRST: evaluating at an arbitrary boot instant would use a
            # stale mid or repeat a slot. max(target) makes an early timer
            # wake-up move on to the next slot instead of repeating this one.
            now = self._now_ms()
            target = next_eval_ms(max(now, target))
            self._sleep(max(0.0, (target - now) / 1000.0))
            if stop_flag and stop_flag():
                break
            try:
                self.run_cycle()
            except Exception as exc:  # noqa: BLE001 — a crashed cycle must never kill the daemon
                logger.error("run_cycle crashed: %s: %s", type(exc).__name__, exc)


def assert_paper_only(config: Dict[str, Any]) -> None:
    """Startup guard (plan §Fase 3): the experiment is paper-only — refuse
    to boot unless the bot config mode is exactly 'paper'. Fail-closed:
    a missing/unknown mode refuses too."""
    mode = (config or {}).get("mode")
    if mode != "paper":
        raise SystemExit(
            f"liquidatefun paper daemon refused: config mode is {mode!r},"
            " not 'paper' — the experiment is paper-only by construction")
