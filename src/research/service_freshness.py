"""Service freshness watchdog — alert when a research daemon stops
writing DATA (boros-shadow 404 incident, 2026-12-03 → detected 2026-12-18).

The FeedSilenceMonitor covers DataBus feeds inside the main engine process.
It structurally cannot see the shadow daemons: they run in separate
containers/processes and write their own SQLite ledgers. The Boros daemon
looped for 15 days logging the same 404 every minute with a FRESH loop
heartbeat (``boros_meta.hb_ts_ms``) and zero data writes — nothing paged.

This monitor probes each ledger directly (mode=ro, short timeout) for the
freshest DATA write — never the loop heartbeat — and pages the existing
notifier through the engine:

* silence    — data age past the per-service threshold: one alert,
               severity ``error`` when the service carries open positions
               (high priority), ``warning`` otherwise;
* repeat     — the same episode re-pages every ``repeat_sec`` (6h) while
               the silence lasts;
* recovery   — one message when fresh data resumes, same severity the
               silence alert used so it reaches the same channel filter.

Episode state persists to a small JSON file so a bot restart neither
re-fires the initial alert nor resets the 6h repeat cadence. A service
whose DB file does not exist is skipped entirely — shadow ledgers only
exist on hosts where that daemon is deployed, so a missing DB means
"not deployed here", never "dead".
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]

REPEAT_SEC = 6 * 3600.0           # re-page cadence while a silence lasts
EVAL_MIN_INTERVAL_SEC = 300.0     # at most one evaluation round per 5 min


@dataclass(frozen=True)
class ServiceProbe:
    """One watched service: where its ledger lives, which SQL proves a
    DATA write, how old data may get, and how to count open positions."""
    service: str
    db_relpath: str
    freshness_sql: str          # scalar: freshest data-write ts, unix ms
    threshold_sec: float
    open_sql: str = ""          # scalar: open-position count ("" = no positions)
    cadence: str = ""           # human cadence label for messages


# Thresholds ≈ 2-3× the writer's own cadence — same philosophy as the
# per-card staleness windows in paper_trades.py, with extra margin because
# a page is far more expensive than a red card.
PROBES: Tuple[ServiceProbe, ...] = (
    ServiceProbe(
        "boros-shadow", "data/research/boros_shadow.db",
        "SELECT MAX(ts_ms) FROM boros_log",
        threshold_sec=3 * 3600.0,          # passes hourly at :00/:05
        open_sql="SELECT COUNT(*) FROM boros_trades WHERE state='open'",
        cadence="passes horários"),
    ServiceProbe(
        "carry-shadow", "data/research/carry_shadow.db",
        "SELECT MAX(ts_ms) FROM events",
        threshold_sec=3 * 3600.0,          # event stream in ~hourly bursts
        open_sql="SELECT COUNT(*) FROM episodes WHERE state='open'",
        cadence="eventos ~horários"),
    ServiceProbe(
        "unlock-shadow", "data/research/unlock_shadow.db",
        "SELECT MAX(ts_ms) FROM unlock_snapshots",
        threshold_sec=36 * 3600.0,         # snapshots daily ~00:30 UTC
        open_sql=("SELECT COUNT(*) FROM unlock_sims"
                  " WHERE kind='event' AND state='open'"),
        cadence="snapshots diários"),
    ServiceProbe(
        "resmom-shadow", "data/research/resmom_shadow.db",
        "SELECT MAX(ts_ms) FROM resmom_nav",
        threshold_sec=36 * 3600.0,         # nav ~daily
        open_sql="SELECT COUNT(*) FROM resmom_positions WHERE status='open'",
        cadence="nav diário"),
    ServiceProbe(
        # the writer behind the ivgate card is the outcome-eval container
        "ivgate/outcome-eval", "data/research/hyperliquid.db",
        "SELECT MAX(evaluated_at_ms) FROM shadow_outcome_scoreboards",
        threshold_sec=8 * 3600.0,          # writer runs every 3h + offset
        cadence="avaliações 3h"),
    ServiceProbe(
        "lf-recorder", "data/liquidatefun/recorder.db",
        "SELECT MAX(ts_fetch_ms) FROM snapshot_cycles",
        threshold_sec=1 * 3600.0,          # snapshot cycle every 10 min
        cadence="ciclos 10min"),
    ServiceProbe(
        "lf-paper", "data/liquidatefun/paper.db",
        "SELECT MAX(ts_ms) FROM lf_decisions",
        threshold_sec=1 * 3600.0,          # models evaluated every 5 min
        open_sql="SELECT COUNT(*) FROM lf_positions WHERE status='open'",
        cadence="avaliações 5min"),
    ServiceProbe(
        "lf-agent", "data/liquidatefun/paper.db",
        "SELECT MAX(ts_ms) FROM lf_agent_decisions",
        threshold_sec=1 * 3600.0,          # fixed Marin decision every 15 min
        cadence="decisões 15min"),
)


@dataclass
class ServiceAlert:
    service: str
    kind: str                   # silence | repeat | recovery
    level: str                  # error | warning — notifier severity
    message: str


def _fmt_age(age_sec: float) -> str:
    if age_sec >= 86400:
        return f"{age_sec / 86400:.1f}d"
    return f"{age_sec / 3600:.1f}h"


class ServiceFreshnessMonitor:
    """Evaluate ledger data freshness and emit paged alert episodes."""

    def __init__(self, state_path: Path,
                 probes: Tuple[ServiceProbe, ...] = PROBES,
                 repeat_sec: float = REPEAT_SEC,
                 root: Path = ROOT) -> None:
        self._state_path = Path(state_path)
        self._probes = probes
        self._repeat_sec = float(repeat_sec)
        self._root = Path(root)
        self._state: Dict[str, Dict[str, Any]] = self._load_state()
        self._last_eval_monotonic = 0.0

    # ─── state persistence ────────────────────────────────────────────

    def _load_state(self) -> Dict[str, Dict[str, Any]]:
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): v for k, v in raw.items()
                        if isinstance(v, dict)}
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001 — corrupt state must never
            logger.warning("service freshness state unreadable: %s", exc)
        return {}

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, indent=1),  # audit-ok: AUDIT-004 — in-project alert-episode state file (data/live/), atomic tmp+replace, same justification as the liquidatefun budget state file
                           encoding="utf-8")
            os.replace(tmp, self._state_path)
        except Exception as exc:  # noqa: BLE001 — losing the cadence memory
            logger.warning("service freshness state save failed: %s", exc)

    # ─── probing ──────────────────────────────────────────────────────

    def _probe_scalar(self, con: sqlite3.Connection, sql: str
                      ) -> Optional[float]:
        row = con.execute(sql).fetchone()
        if row is None or row[0] is None:
            return None
        try:
            return float(row[0])
        except (TypeError, ValueError):
            return None

    def probe_service(self, probe: ServiceProbe,
                      now_ms: int) -> Optional[Tuple[Optional[float], int]]:
        """(last_data_ts_ms, open_positions) or None when unmeasurable
        this round (DB missing here, locked, or schema absent).

        Zero data rows fall back to the DB file's creation time as the
        earliest possible silence anchor — a daemon that never wrote data
        since its ledger was created is silent by definition, but a
        newborn ledger gets its first-write grace inside the threshold.
        """
        db_path = self._root / probe.db_relpath
        if not db_path.exists():
            return None
        try:
            con = sqlite3.connect(
                f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            try:
                last_ts = self._probe_scalar(con, probe.freshness_sql)
                open_n = 0
                if probe.open_sql:
                    try:
                        open_n = int(
                            self._probe_scalar(con, probe.open_sql) or 0)
                    except sqlite3.OperationalError:
                        open_n = 0
            finally:
                con.close()
        except sqlite3.OperationalError as exc:
            # missing table (schema not created yet) or a transient lock —
            # neither is evidence of silence
            logger.debug("freshness probe %s unreadable: %s",
                         probe.service, exc)
            return None
        except Exception as exc:  # noqa: BLE001
            logger.debug("freshness probe %s failed: %s", probe.service, exc)
            return None
        if last_ts is None:
            try:
                last_ts = db_path.stat().st_ctime * 1000.0
            except OSError:
                return None
        return last_ts, open_n

    # ─── evaluation ───────────────────────────────────────────────────

    def evaluate(self, now_ms: Optional[int] = None,
                 force: bool = False) -> List[ServiceAlert]:
        """One round over every probe. Throttled to one round per
        EVAL_MIN_INTERVAL_SEC unless forced — the funding-poll loop calls
        this far more often than freshness precision requires."""
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_eval_monotonic
                          < EVAL_MIN_INTERVAL_SEC):
            return []
        self._last_eval_monotonic = now_mono
        now_ms = now_ms or int(time.time() * 1000)
        out: List[ServiceAlert] = []
        dirty = False
        for probe in self._probes:
            res = self.probe_service(probe, now_ms)
            if res is None:
                continue
            last_ts, open_n = res
            age_sec = max(0.0, (now_ms - last_ts) / 1000.0)
            st = self._state.setdefault(probe.service, {})
            silent = age_sec > probe.threshold_sec
            if silent:
                high = open_n > 0
                level = "error" if high else "warning"
                prio = (f" — PRIORIDADE ALTA: {open_n} posição(ões) aberta(s)"
                        if high else "")
                base = (f"SERVICE SILENT: `{probe.service}` sem escrita de "
                        f"dados há {_fmt_age(age_sec)} "
                        f"(limite {_fmt_age(probe.threshold_sec)}, "
                        f"cadência {probe.cadence}){prio}")
                if st.get("status") != "silent":
                    st["status"] = "silent"
                    st["since_ms"] = now_ms
                    st["last_alert_ms"] = now_ms
                    st["level"] = level
                    dirty = True
                    out.append(ServiceAlert(
                        probe.service, "silence", level, base))
                elif (now_ms - float(st.get("last_alert_ms") or 0)
                      >= self._repeat_sec * 1000.0):
                    st["last_alert_ms"] = now_ms
                    st["level"] = level
                    dirty = True
                    since_h = _fmt_age((now_ms - float(
                        st.get("since_ms") or now_ms)) / 1000.0)
                    out.append(ServiceAlert(
                        probe.service, "repeat", level,
                        base + f" — episódio aberto há {since_h}"))
            else:
                if st.get("status") == "silent":
                    level = str(st.get("level") or "warning")
                    since_h = _fmt_age((now_ms - float(
                        st.get("since_ms") or now_ms)) / 1000.0)
                    out.append(ServiceAlert(
                        probe.service, "recovery", level,
                        f"SERVICE RECOVERED: `{probe.service}` voltou a "
                        f"escrever dados — silêncio durou {since_h}"))
                if st.get("status") != "ok" or "since_ms" in st:
                    st["status"] = "ok"
                    st.pop("since_ms", None)
                    st.pop("last_alert_ms", None)
                    st.pop("level", None)
                    dirty = True
        if dirty:
            self._save_state()
        return out
