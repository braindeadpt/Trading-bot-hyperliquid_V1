"""M5 trading loop — the deterministic executor of the agent's spec.

Two-loop architecture (owner directive 2026-12-19, plan §FASE 6):
- THIS loop is ours: deterministic code, no LLM anywhere in the decision
  path. Every cycle it applies the ACTIVE spec to the recorded data and
  decides through paper.py exactly like M1–M4 (same §3 costs, 1 000 USD
  notional, one position per symbol, experiment_start.json gate, dry
  without it).
- The research loop (research.py) can only ever stage a candidate spec in
  lf_m5_specs with status 'pending'. Activation happens HERE, at the first
  cycle strictly after the proposal — "a mudança só produz efeitos no ciclo
  seguinte". Activation re-validates fail-closed: an invalid spec never
  trades, the previous one stays, the rejection is recorded.

Anti-look-ahead: entries evaluate at the cycle instant with the same
point-in-time feature computation the backtest uses (one code path); exits
scan only closed 1m candles through paper.scan_exit, which already freezes
each position's own SL/TP/hold at entry — a spec change NEVER moves the
exits of an already-open trade.

Spec-less state: until the first valid spec activates, every coin cycle is
recorded as not_decided/no_spec — visible in lf_decisions like any cause.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from ..daemon import CYCLE_MS, MINUTE_MS, PaperDaemon, next_eval_ms
from ..models import COINS, EXPERIMENT_START_PATH, entries_open, experiment_started, experiment_window_end_ms
from ..paper import MATURITY_MS, PaperLedger
from .features import FEATURE_NAMES, SqlFeatureSource, compute_features
from .spec import decide_direction, diff_specs, spec_sha256, validate_spec
from .store import M5Store

logger = logging.getLogger(__name__)

MODEL = "M5"


class M5TradingEngine:
    """One deterministic trading loop for model M5. All time injectable."""

    def __init__(
        self,
        ledger: PaperLedger,
        store: M5Store,
        recorder_db: Path,
        bot_db: Path,
        start_path: Path = EXPERIMENT_START_PATH,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self.ledger = ledger
        self.store = store
        self.start_path = Path(start_path)
        self._now_ms = now_ms
        # infrastructure reuse: the daemon's generic read/scan/funding
        # machinery is model-agnostic — M5 gets the same §3 treatment
        self.infra = PaperDaemon(ledger, recorder_db=recorder_db,
                                 bot_db=bot_db, start_path=start_path,
                                 models=(), now_ms=now_ms)
        self.features = SqlFeatureSource(recorder_db, bot_db)

    def close(self) -> None:
        self.infra.close()
        self.features.close()

    # -- spec lifecycle ------------------------------------------------------

    def active_spec(self) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
        """(spec dict, sha256, name) of the active spec — (None, None, None)
        before the first activation."""
        row = self.store.active_spec_row()
        if row is None:
            return None, None, None
        try:
            spec = json.loads(row["spec_json"])
        except Exception:
            return None, None, None
        return spec, row["sha256"], row.get("name")

    def activate_pending(self, t_ms: int) -> Optional[Dict[str, Any]]:
        """Activate the newest pending spec when its proposal cycle ended.
        Returns an activation summary or None. Fail-closed in both directions:
        re-validation failure rejects the candidate; anything pending too
        long behind a newer candidate is superseded, never skipped silently."""
        pending = self.store.specs_by_status("pending")
        if not pending:
            return None
        # strictly after the proposal instant = the next cycle at the earliest
        due = [p for p in pending if int(p["proposed_ts_ms"]) < t_ms]
        if not due:
            return None
        winner = due[-1]
        for older in due[:-1]:
            self.store.set_spec_status(older["sha256"], "superseded",
                                       cause="superseded_before_activation")
        old_row = self.store.active_spec_row()
        old_spec: Optional[Dict[str, Any]] = None
        old_sha: Optional[str] = None
        if old_row is not None:
            old_sha = old_row["sha256"]
            try:
                old_spec = json.loads(old_row["spec_json"])
            except Exception:
                old_spec = None
        try:
            candidate = json.loads(winner["spec_json"])
        except Exception:
            candidate = None
        spec, causes = validate_spec(candidate, FEATURE_NAMES) if candidate is not None \
            else (None, ["spec_json_unparseable"])
        if spec is None:
            self.store.set_spec_status(winner["sha256"], "invalid",
                                       cause="revalidation_failed:" + ",".join(causes or []))
            logger.warning("M5 pending spec %s failed revalidation at activation: %s",
                           winner["sha256"][:12], causes)
            return {"activated": False, "sha256": winner["sha256"], "causes": causes}
        sha = spec_sha256(spec)
        # ledger snapshot at the moment of the change — NAV continuity is the
        # whole point: no reset, ever (owner directive item 6)
        marks: Dict[str, float] = {}
        for coin in COINS:
            row = self.infra.freshest_mid(coin, t_ms)
            if row and row.get("mid") is not None:
                marks[coin] = float(row["mid"])
        nav, _, _ = self.ledger.nav_now(MODEL, marks)
        pnl = self.ledger.realized_pnl(MODEL)
        self.store.insert_change(
            ts_ms=t_ms, old_sha256=old_sha, new_sha256=sha,
            diff_json=json.dumps(diff_specs(old_spec, spec), ensure_ascii=False, default=str),
            justification=winner.get("justification"),
            sources_json=winner.get("sources_json"),
            backtest_json=winner.get("backtest_json"),
            pitfalls_json=winner.get("pitfalls_json"),
            pnl_usd=pnl, nav=nav, spec_name=spec.get("name"),
            session_uuid=winner.get("session_uuid"))
        if old_row is not None:
            self.store.set_spec_status(old_row["sha256"], "superseded",
                                       cause="replaced")
        self.store.set_spec_status(winner["sha256"], "active", effective_ts_ms=t_ms)
        logger.info("M5 spec activated: %s (%s) sha=%s nav=%.2f",
                    spec.get("name"), "initial" if old_sha is None else "change",
                    sha[:12], nav)
        return {"activated": True, "sha256": sha, "name": spec.get("name"),
                "old_sha256": old_sha, "nav": nav}

    # -- entries ---------------------------------------------------------------

    def _evaluate_entry(self, spec: Dict[str, Any], sha: str, coin: str,
                        t_ms: int, dry: bool,
                        entries_allowed: bool = True) -> None:
        led = self.ledger
        detail: Dict[str, Any] = {"spec_sha256": sha, "spec_name": spec.get("name")}
        feats = compute_features(self.features, coin, t_ms)
        needed = sorted({c["feature"]
                         for side in (spec.get("entries") or {}).values()
                         for c in (side or {}).get("conditions", [])})
        detail["features"] = {k: feats.get(k) for k in needed}
        missing = [k for k in needed if feats.get(k) is None]
        pos = led.get_open_position(MODEL, coin)
        direction, cause = decide_direction(spec, feats)
        if missing:
            detail["missing_features"] = missing
        if pos is not None:
            led.record_decision(t_ms, MODEL, coin, "hold", dry=dry, cause=None,
                                detail=detail, agent_version=sha)
            return
        if direction is None:
            led.record_decision(t_ms, MODEL, coin, "no_entry", dry=dry,
                                cause=cause if not missing else f"{cause}+missing_features",
                                detail=detail, agent_version=sha)
            return
        # direction fires — entry needs the fresh recorded mid exactly like M1–M4
        mid, mid_cause = self.infra.fresh_mid_price(coin, t_ms)
        if mid is None:
            led.record_decision(t_ms, MODEL, coin, "not_decided", dry=dry,
                                cause=mid_cause, detail=detail, agent_version=sha)
            return
        detail["mid"] = mid
        detail["direction"] = direction
        if dry:
            led.record_decision(t_ms, MODEL, coin, direction, dry=True,
                                cause="dry_gate", detail=detail, agent_version=sha)
            return
        if not entries_allowed:
            # window_end passed — direction recorded for the trail, no entry;
            # exits keep scanning in run_cycle regardless
            led.record_decision(t_ms, MODEL, coin, direction, dry=False,
                                cause="window_end", detail=detail, agent_version=sha)
            return
        exits = spec["exit"]
        pos_id = led.open_position(
            MODEL, coin, direction, t_ms, mid, agent_version=sha,
            sl_pct=float(exits["sl_pct"]), tp_pct=float(exits["tp_pct"]),
            hold_hours=float(exits["hold_hours"]))
        if pos_id is None:
            led.record_decision(t_ms, MODEL, coin, "no_entry", dry=dry,
                                cause="position_exists", detail=detail,
                                agent_version=sha)
            return
        st = led.get_state(MODEL)
        if not st.get("first_trade_ts_ms"):
            led.set_state(MODEL, st["state"], st.get("cause"),
                          first_trade_ts_ms=t_ms)
        led.record_decision(t_ms, MODEL, coin, direction, dry=False, cause=None,
                            detail=detail, agent_version=sha)

    # -- Emenda 2 verdict ---------------------------------------------------------

    def _run_benchmark(self) -> Optional[Dict[str, Any]]:
        """B1/B2 benchmark + verdict for the current book.

        The implementation is the model-generic liquidatefun.benchmark —
        M5 keeps no private statistics path. experiment_start.json supplies
        the B2 timing window; the spec table supplies per-spec cadences.
        """
        try:
            from ..benchmark import run_model_benchmark
            return run_model_benchmark(
                self.ledger, self.infra.recorder_db, self.infra.bot_db, MODEL,
                start_path=self.start_path, m5_db=self.store.db_path)
        except Exception as exc:  # noqa: BLE001 — a benchmark failure never breaks trading
            logger.error("M5 benchmark crashed: %s: %s", type(exc).__name__, exc)
            return None

    def _emenda2_verdict(self, t_ms: int) -> Optional[str]:
        """The terminal verdict tree of Emenda 2, persisted with its evidence."""
        result = self._run_benchmark()
        if result is None:
            return None  # remain flat and retry without publishing a verdict
        verdict = str(result.get("verdict") or "INCONCLUSIVO")
        self.store.meta_set("final_benchmark",
                            json.dumps(result, ensure_ascii=False, default=str))
        self.ledger.record_benchmark(MODEL, t_ms, result)
        return verdict

    def _ensure_benchmark_recorded(self, t_ms: int) -> None:
        if (self.store.meta_get("final_benchmark") is not None
                and self.ledger.latest_benchmark(MODEL) is not None):
            return
        result = self._run_benchmark()
        if result is not None:
            self.store.meta_set("final_benchmark",
                                json.dumps(result, ensure_ascii=False, default=str))
            self.ledger.record_benchmark(MODEL, t_ms, result)

    def _ensure_window_benchmark(self, t_ms: int) -> bool:
        """Persist final B1/B2 evidence once after window_end when M5 is flat.

        Like the M1–M4 daemon path, this is evidence recording only — it does
        not move the existing state machine. Because no entries can open after
        window_end, the first flat cycle after it is already the final book.
        """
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

    # -- the cycle ---------------------------------------------------------------

    def run_cycle(self, t_ms: Optional[int] = None) -> Dict[str, Any]:
        """One 5-min cycle: activate → exits → nav → kills → entries.
        Same ordering as the M1–M4 daemon, same terminal states."""
        now = t_ms if t_ms is not None else self._now_ms()
        t = int(now)  # real instant — see daemon.EVAL_OFFSET_MS
        slot = (t // CYCLE_MS) * CYCLE_MS  # cadence grid only
        summary: Dict[str, Any] = {"ts_ms": t, "model": MODEL}
        led = self.ledger
        dry = not experiment_started(self.start_path)
        summary["dry"] = dry
        # owner directive 2026-12-19 — after window_end no NEW positions
        # open; the book keeps closing by the normal SL/TP/hold rules
        open_for_entries = entries_open(self.start_path, t)

        activation = self.activate_pending(t)
        if activation is not None:
            summary["activation"] = activation

        spec, sha, _name = self.active_spec()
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

        # exits first — the scan never waits for anything
        for pos in led.open_positions(MODEL):
            if self.infra.evaluate_position(pos, t, dry=dry):
                summary["exits"] = summary.get("exits", 0) + 1

        marks: Dict[str, float] = {}
        for coin in COINS:
            row = self.infra.freshest_mid(coin, t)
            if row and row.get("mid") is not None:
                marks[coin] = float(row["mid"])
        nav, realized, unrealized = led.nav_now(MODEL, marks)
        n_closed = len(led.closed_trades(MODEL))
        led.record_nav(t, MODEL, nav, realized, unrealized, n_closed)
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
                led.set_state(MODEL, final, led.get_state(MODEL)["cause"],
                              verdict=verdict)
                state = final
                summary["terminal"] = final
                summary["verdict"] = verdict
            else:
                summary["closing_remaining"] = remaining

        # M5 maturity: flat book after the 90-day clock → the Emenda 2 verdict
        # is computed by benchmark.py (CANDIDATO/FAIL/INCONCLUSIVO); the state
        # machine only stops the trading here, it never declares PASS.
        if state == "maturing" and not led.open_positions(MODEL):
            verdict = self._emenda2_verdict(t)
            if verdict is None:
                summary["benchmark_pending"] = True
                summary["state_out"] = state
                return summary
            final = "inconclusive" if verdict == "INCONCLUSIVO" else "closed"
            led.set_state(MODEL, final, led.get_state(MODEL)["cause"],
                          verdict=verdict)
            state = final
            summary["terminal"] = final
            summary["verdict"] = verdict

        # a kill closeout that finishes also gets the benchmark recorded —
        # the verdict column stays KILL (a kill is terminal by itself), but
        # the replica distribution is evidence either way
        if summary.get("verdict") in ("KILL",) or \
                (state in ("closed", "inconclusive") and summary.get("terminal")):
            self._ensure_benchmark_recorded(t)

        # end-of-window statistical evidence — entries are already closed by
        # then, so the first flat cycle is the final book
        if self._ensure_window_benchmark(t):
            summary["benchmark"] = True

        # entries only while running, on the active spec's own cadence grid
        if state == "running":
            if spec is None or sha is None:
                for coin in COINS:
                    led.record_decision(t, MODEL, coin, "not_decided", dry=dry,
                                        cause="no_spec", detail={}, agent_version=None)
                summary["cause"] = "no_spec"
            else:
                cadence_ms = int(spec["cadence_minutes"]) * MINUTE_MS
                if slot % cadence_ms == 0:
                    for coin in spec["coins"]:
                        self._evaluate_entry(spec, sha, coin, t, dry,
                                             entries_allowed=open_for_entries)
                    summary["evaluated"] = True
                summary["cadence_minutes"] = spec["cadence_minutes"]

        summary["state_out"] = led.get_state(MODEL)["state"]
        return summary

    # -- daemon loop ------------------------------------------------------------

    def run_forever(self, stop_flag: Optional[Callable[[], bool]] = None,
                    sleep_s: Callable[[float], None] = time.sleep) -> None:
        logger.info("M5 trading loop starting — ledger=%s", self.ledger.db_path)
        target = 0
        while not (stop_flag and stop_flag()):
            # same schedule as the M1–M3 daemon: wait first, one run per slot
            now = self._now_ms()
            target = next_eval_ms(max(now, target))
            sleep_s(max(0.0, (target - now) / 1000.0))
            if stop_flag and stop_flag():
                break
            try:
                self.run_cycle()
            except Exception as exc:  # noqa: BLE001 — a crashed cycle never kills the loop
                logger.error("M5 run_cycle crashed: %s: %s", type(exc).__name__, exc)
