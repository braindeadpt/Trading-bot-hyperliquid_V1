"""paper_trades — unified read-only layer over every strategy ledger.

Post-cutover dashboard reorganization (2026-11-03): the single place the
dashboard reads strategy cards, per-strategy detail and the merged trades
feed. Composes on top of the same ledgers ``paper_ledger`` reads — this
module never writes and never changes how strategies persist.

Row shapes (stable):

    card    per living strategy — state, open n, net, apy, wr,
            n/n_readout + readout date, equity sparkline
    detail  open positions, closed trades, equity + drawdown series
    feed    one merged line per closed trade across every ledger

Everything opened read-only (sqlite ``mode=ro``); a missing or locked
ledger degrades that fragment to ``None``/``[]`` — never a 500.
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
_RESEARCH = ROOT / "data" / "research"
_LIVE = ROOT / "data" / "live"

_MS_DAY = 86_400_000
_MS_YEAR = 365.25 * _MS_DAY
_SPARK_MAX = 120          # sparkline point cap per series
# Display-layer freshness for LF position marks. The recorder tape writes
# one mid per coin every MIDS_PERIOD_S (300s, prereg-frozen), so the
# freshest reproducible mark is routinely up to 300s old — the 60s
# decision-time threshold (FRESHNESS_MID_MS) would hide unrealized PnL
# ~80% of the time. Display staleness must mean "recorder broken", i.e.
# more than two full tape cycles without a write. Kept in sync with
# recorder.MIDS_PERIOD_S by tests/test_dashboard_data_integrity.py.
_LF_DISPLAY_MARK_STALE_MS = 600_000
# Per-ledger staleness thresholds — each writer has its own cadence
# (hourly verdicts, minutely marks, daily nav), so one global window
# would either false-alarm slow writers or miss dead fast ones.
_STALE_JEV = 90 * 60_000      # judge verdicts hourly
_STALE_CARRY = 90 * 60_000    # events arrive in ~hourly bursts
_STALE_UNLOCK = 30 * 3_600_000 # snapshots daily ~00:30 UTC
_STALE_BOROS = 90 * 60_000    # snapshot + marks hourly (log: :00 and :05)
_STALE_RESMOM = 30 * 3_600_000  # nav ~daily
_STALE_IVGATE = 12 * 3_600_000  # board re-eval on demand

# Living strategies shown on the main page, in display order. `id` is the
# stable key used by /api/paper_strategy/<id> and the frontend card click.
STRATEGY_IDS: Tuple[str, ...] = (
    "jev", "carry", "unlock", "boros", "resmom", "ivgate", "fundcarry",
)

# UnlockShort registered read (docs/ops/PREREGISTER_UNLOCK_SHADOW.md §6):
# "n >= 15 closed eligible events or 2027-10-14, whichever comes first";
# "fewer than 15 eligible events at expiry -> INCONCLUSIVE". Kept equal to
# paper_ledger._unlock_row (a test pins the equality).
_UNLOCK_N_READOUT = 15
_UNLOCK_READOUT_MS = int(datetime(2027, 10, 14, tzinfo=timezone.utc)
                         .timestamp() * 1000)

# FundCarry Phase 1 (historical backtest, not paper) result artifact.
_FUNDCARRY_JSON = ROOT / "data" / "backtests" / "fundcarry" / "phase1_result.json"


def _fmt_day(ms: Optional[int]) -> str:
    """UTC dd/mm/yyyy — year included so a 2027 readout is never read as 2026."""
    if ms is None:
        return "—"
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%d/%m/%Y")


def _ro(path: Path, timeout: float = 6.0) -> Optional[sqlite3.Connection]:
    if not path.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                              timeout=timeout)
        con.row_factory = sqlite3.Row
        return con
    except Exception:  # noqa: BLE001
        return None


def _downsample(series: List[Tuple[int, float]],
                cap: int = _SPARK_MAX) -> List[Tuple[int, float]]:
    if len(series) <= cap:
        return series
    step = len(series) / cap
    out = [series[int(i * step)] for i in range(cap)]
    if out[-1] != series[-1]:
        out.append(series[-1])
    return out


def _wr(rows: List[Optional[float]]) -> Optional[float]:
    vals = [r for r in rows if r is not None]
    if not vals:
        return None
    return round(100.0 * sum(1 for v in vals if v > 0) / len(vals), 1)


def _age_state(last_write_ms: Optional[int], has_open: bool,
               now_ms: int, stale_ms: int = 3_600_000) -> Tuple[str, str]:
    """running | no_signal | error — from ledger write freshness.

    ``last_write_ms`` is the freshest ledger timestamp (mark, episode
    event, rebalance, probe event). Fresh + nothing open -> the daemon
    ran but produced no position yet (``no_signal``); stale -> ``error``.
    """
    if last_write_ms is None:
        return "error", "sem escritas"
    age = now_ms - last_write_ms
    if age > stale_ms:
        return "error", f"stale {int(age / 60_000)}m"
    if has_open:
        return "running", "em posição"
    return "no_signal", "sem sinal"


# Minimum closed observations before an annualized figure is treated as
# more than noise. Annualizing 2 trades (or 1 week) extrapolates a tiny
# sample by ~50x, so below this the APY is still shown (owner wants every
# number) but flagged `apy_indicative`. 10 = a coarse floor, not a
# significance test. `n` is the card's own closed-observation count:
# closed trades (Boros) or closed weeks (ResMom); a missing n counts as 0.
APY_MIN_N = 10


def _mark_apy_reliability(card: Dict[str, Any]) -> None:
    """Add apy_indicative / apy_n to a card that reports an APY."""
    if card.get("apy") is None:
        return
    try:
        n = int(card.get("n") or 0)
    except (TypeError, ValueError):
        n = 0
    card["apy_n"] = n
    card["apy_indicative"] = n < APY_MIN_N


def _base_card(sid: str, name: str, kind: str, n_readout=None,
               readout_ms=None, prereg_state="") -> Dict[str, Any]:
    return {
        "id": sid, "name": name, "kind": kind,
        "state": "error", "state_detail": "sem dados",
        "n_open": 0, "open_unreal_usd": None,
        "net": None, "net_unit": "usd",
        "apy": None, "wr": None,
        "n": None, "n_readout": n_readout,
        "readout_ms": readout_ms,
        "prereg_state": prereg_state,
        "equity": [],
    }


# ── JevJudge — paper execution (bot.db) ───────────────────────────────

def _jev_card(now_ms: int) -> Dict[str, Any]:
    card = _base_card(
        "jev", "JevJudge v2", "execution",
        prereg_state="EXPERIMENT")
    con = _ro(_LIVE / "bot.db")
    if con is None:
        return card
    try:
        r = con.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(pnl_usd),0) pnl,"
            " COALESCE(SUM(CASE WHEN pnl_usd>0 THEN 1 ELSE 0 END),0) w,"
            " MAX(COALESCE(exit_time,entry_time)) last_ts"
            " FROM trades WHERE strategy='JevJudge' AND status='closed'"
        ).fetchone()
        # n = the gated count (post-boundary, non-stale, deduped,
        # one-open-per-symbol) — the number the kill read actually
        # uses, not the raw closed-trade total.
        try:
            from scripts.research.jev_eval import (
                GEOMETRY_BOUNDARY_MS, _independent_trades,
                is_stale_verdict, split_duplicate_verdicts)
            grow = con.execute(
                "SELECT symbol, entry_time, exit_time, signal_metadata"
                " FROM trades WHERE strategy='JevJudge' AND status='closed'"
                " AND entry_time > ? ORDER BY entry_time",
                (GEOMETRY_BOUNDARY_MS,)).fetchall()
            trows = [dict(x) for x in grow]
            trows = [t for t in trows
                     if not is_stale_verdict(t["signal_metadata"],
                                             int(t["entry_time"]))]
            trows, _dupes = split_duplicate_verdicts(trows)
            card["n"] = len(_independent_trades(trows))
        except Exception:  # noqa: BLE001 — fall back to raw count
            card["n"] = int(r["c"])
        card["net"] = round(float(r["pnl"]), 2)
        card["wr"] = (round(100.0 * int(r["w"]) / int(r["c"]), 1)
                      if r["c"] else None)
        card["n_open"] = int(con.execute(
            "SELECT COUNT(*) c FROM trades WHERE strategy='JevJudge'"
            " AND status='open'").fetchone()["c"])
        # unrealized PnL of open rows vs latest candle close
        opens = con.execute(
            "SELECT symbol, side, size, entry_price FROM trades"
            " WHERE strategy='JevJudge' AND status='open'").fetchall()
        unreal = 0.0
        for o in opens:
            px = con.execute(
                "SELECT close FROM candles_1m WHERE symbol=?"
                " ORDER BY timestamp_ms DESC LIMIT 1", (o["symbol"],)
            ).fetchone()
            if px and px["close"]:
                sign = 1.0 if str(o["side"]).lower() in ("long", "buy") else -1.0
                unreal += sign * (px["close"] - o["entry_price"]) * o["size"]
        card["open_unreal_usd"] = round(unreal, 2)
        eq = con.execute(
            "SELECT exit_time ts, pnl_usd FROM trades"
            " WHERE strategy='JevJudge' AND status='closed'"
            " AND exit_time IS NOT NULL ORDER BY exit_time"
        ).fetchall()
        cum = 0.0
        series: List[Tuple[int, float]] = []
        for e in eq:
            cum += float(e["pnl_usd"] or 0.0)
            series.append((int(e["ts"]), round(cum, 4)))
        card["equity"] = _downsample(series)
        # JevJudge was formally KILLED on 2026-11-11 (indep_n=325 >= 100,
        # net PF=0.8373 <= 1.0) and hl-jev-judge is stopped. Report 'closed'
        # instead of 'error · stale' once open paper rows drain.
        if card["n_open"] > 0:
            card["state"], card["state_detail"] = "running", "drenando posições abertas (KILLED)"
        else:
            card["state"], card["state_detail"] = "closed", "KILLED 11/11 · PF 0.84"
        return card
    except Exception:  # noqa: BLE001
        return card
    finally:
        con.close()


def _jev_detail(now_ms: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {"open": [], "closed": [], "equity": [], "dd": []}
    con = _ro(_LIVE / "bot.db")
    if con is None:
        return out
    try:
        opens = con.execute(
            "SELECT symbol, side, size, entry_price, entry_time"
            " FROM trades WHERE strategy='JevJudge' AND status='open'"
            " ORDER BY entry_time DESC").fetchall()
        for o in opens:
            px = con.execute(
                "SELECT close FROM candles_1m WHERE symbol=?"
                " ORDER BY timestamp_ms DESC LIMIT 1", (o["symbol"],)
            ).fetchone()
            mark = px["close"] if px else None
            sign = 1.0 if str(o["side"]).lower() in ("long", "buy") else -1.0
            unreal = (sign * (mark - o["entry_price"]) * o["size"]
                      if mark else None)
            out["open"].append({
                "symbol": o["symbol"], "side": o["side"],
                "size": o["size"], "entry": o["entry_price"],
                "mark": mark, "unreal_usd": unreal,
                "entry_ms": o["entry_time"]})
        rows = con.execute(
            "SELECT symbol, side, size, entry_price, exit_price, pnl_usd,"
            " pnl_pct, entry_time, exit_time, exit_reason FROM trades"
            " WHERE strategy='JevJudge' AND status='closed'"
            " ORDER BY exit_time DESC LIMIT 200").fetchall()
        for t in rows:
            out["closed"].append({
                "symbol": t["symbol"], "side": t["side"], "size": t["size"],
                "entry": t["entry_price"], "exit": t["exit_price"],
                "pnl_usd": t["pnl_usd"], "pnl_pct": t["pnl_pct"],
                "funding_usd": None, "fees_usd": None,
                "entry_ms": t["entry_time"], "exit_ms": t["exit_time"],
                "reason": t["exit_reason"]})
        cum = 0.0
        series: List[Tuple[int, float]] = []
        for t in reversed(rows):
            if t["exit_time"]:
                cum += float(t["pnl_usd"] or 0.0)
                series.append((int(t["exit_time"]), round(cum, 4)))
        out["equity"] = series
        # Drawdown % of the paper base ($10k initial_capital) so the modal's
        # "max DD %" is comparable across strategies.
        peak = 10_000.0
        for ts, v in series:
            eq_usd = 10_000.0 + v
            peak = max(peak, eq_usd)
            out["dd"].append((ts, round((eq_usd - peak) / peak * 100.0, 4)
                              if peak else 0.0))
        return out
    except Exception:  # noqa: BLE001
        return out
    finally:
        con.close()


# ── CarryA1 spot–perp (carry_shadow.db) ───────────────────────────────

def _carry_card(now_ms: int) -> Dict[str, Any]:
    card = _base_card(
        "carry", "CarryA1 spot–perp", "shadow",
        prereg_state="in_progress")
    con = _ro(_RESEARCH / "carry_shadow.db")
    if con is None:
        return card
    try:
        st = con.execute(
            "SELECT state, COUNT(*) c FROM episodes GROUP BY state"
        ).fetchall()
        states = {r["state"]: int(r["c"]) for r in st}
        card["n"] = states.get("closed", 0)
        card["n_open"] = states.get("open", 0)
        agg = con.execute(
            "SELECT COALESCE(SUM(realized_pnl),0) pnl,"
            " COALESCE(SUM(cum_f),0) fund, MAX(COALESCE(closed_ms,"
            " opened_ms, entry_decision_ms)) last_ts FROM episodes"
        ).fetchone()
        card["net"] = round(float(agg["pnl"]) + float(agg["fund"]), 4)
        wr_rows = con.execute(
            "SELECT realized_pnl + cum_f p FROM episodes"
            " WHERE state='closed'").fetchall()
        card["wr"] = _wr([r["p"] for r in wr_rows])
        cum = 0.0
        series: List[Tuple[int, float]] = []
        for e in con.execute(
                "SELECT closed_ms ts, realized_pnl + cum_f p FROM episodes"
                " WHERE state='closed' AND closed_ms IS NOT NULL"
                " ORDER BY closed_ms").fetchall():
            cum += float(e["p"] or 0.0)
            series.append((int(e["ts"]), round(cum, 6)))
        card["equity"] = _downsample(series)
        # Heartbeat = writer's events stream (fills/rebalances/marks) —
        # episodes stay open for days so last-episode is not a liveness sign.
        hb = None
        try:
            hb_row = con.execute("SELECT MAX(ts_ms) ts FROM events").fetchone()
            hb = hb_row["ts"] if hb_row else None
        except sqlite3.OperationalError:
            card["_hb_failed"] = True
        dead = con.execute(
            "SELECT value FROM meta WHERE key='dead'").fetchone()
        if dead and dead["value"]:
            card["state"], card["state_detail"] = "error", str(dead["value"])[:60]
        else:
            card["state"], card["state_detail"] = _age_state(
                hb or agg["last_ts"], card["n_open"] > 0, now_ms, _STALE_CARRY)
        return card
    except Exception:  # noqa: BLE001
        return card
    finally:
        con.close()


def _carry_detail(now_ms: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {"open": [], "closed": [], "equity": [], "dd": []}
    con = _ro(_RESEARCH / "carry_shadow.db")
    if con is None:
        return out
    try:
        for e in con.execute(
                "SELECT pair, perp, q, margin, cum_f, realized_pnl, p0, s0,"
                " opened_ms FROM episodes WHERE state='open'"
                " ORDER BY opened_ms DESC").fetchall():
            out["open"].append({
                "symbol": f"{e['pair']}/{e['perp']}", "side": "spot+perp",
                "size": e["q"], "entry": e["s0"], "mark": None,
                "unreal_usd": e["realized_pnl"] + e["cum_f"],
                "entry_ms": e["opened_ms"]})
        cum = 0.0
        for e in con.execute(
                "SELECT pair, perp, realized_pnl, cum_f, cost_bps, margin,"
                " opened_ms, closed_ms, close_reason FROM episodes"
                " WHERE state IN ('closed','liquidated','aborted')"
                " ORDER BY closed_ms DESC LIMIT 200").fetchall():
            pnl = float(e["realized_pnl"] or 0.0) + float(e["cum_f"] or 0.0)
            out["closed"].append({
                "symbol": f"{e['pair']}/{e['perp']}", "side": "spot+perp",
                "size": e["margin"], "entry": None, "exit": None,
                "pnl_usd": round(pnl, 6), "pnl_pct": None,
                "funding_usd": e["cum_f"], "fees_usd": e["cost_bps"],
                "entry_ms": e["opened_ms"], "exit_ms": e["closed_ms"],
                "reason": e["close_reason"]})
            if e["closed_ms"]:
                cum += pnl
                out["equity"].append((int(e["closed_ms"]), round(cum, 6)))
        out["equity"].sort(key=lambda x: x[0])
        return out
    except Exception:  # noqa: BLE001
        return out
    finally:
        con.close()


# ── UnlockShort (unlock_shadow.db) ────────────────────────────────────

def _unlock_card(now_ms: int) -> Dict[str, Any]:
    card = _base_card(
        "unlock", "UnlockShort", "shadow",
        prereg_state="in_progress")
    con = _ro(_RESEARCH / "unlock_shadow.db")
    if con is None:
        _apply_unlock_readout(card, now_ms)
        return card
    try:
        st = con.execute(
            "SELECT state, COUNT(*) c FROM unlock_sims WHERE kind='event'"
            " GROUP BY state").fetchall()
        states = {r["state"]: int(r["c"]) for r in st}
        card["n"] = states.get("closed", 0)
        card["n_open"] = states.get("open", 0)
        # Readout threshold (§6): only events closed at/before the
        # deadline count. Events closed later stay in `n` for display but
        # must never flip a post-deadline INCONCLUSIVO.
        card["_n_by_deadline"] = int(con.execute(
            "SELECT COUNT(*) c FROM unlock_sims WHERE kind='event'"
            " AND state='closed' AND priced_out_ms <= ?",
            (_UNLOCK_READOUT_MS,)).fetchone()["c"])
        agg = con.execute(
            "SELECT COALESCE(SUM(net_usd),0) net, COALESCE(SUM(gross_usd),0)"
            " g, MAX(priced_out_ms) last_ts FROM unlock_sims"
            " WHERE kind='event' AND state='closed'").fetchone()
        card["net"] = round(float(agg["net"]), 4)
        wr_rows = con.execute(
            "SELECT net_usd p FROM unlock_sims WHERE kind='event'"
            " AND state='closed'").fetchall()
        card["wr"] = _wr([r["p"] for r in wr_rows])
        cum = 0.0
        series: List[Tuple[int, float]] = []
        for e in con.execute(
                "SELECT priced_out_ms ts, net_usd FROM unlock_sims"
                " WHERE kind='event' AND state='closed'"
                " AND priced_out_ms IS NOT NULL"
                " ORDER BY priced_out_ms").fetchall():
            cum += float(e["net_usd"] or 0.0)
            series.append((int(e["ts"]), round(cum, 4)))
        card["equity"] = _downsample(series)
        # Heartbeat = periodic snapshot writer, not event closes (monthly).
        # Non-fatal: a transient writer lock on snapshots shouldn't blank
        # the whole card — fall back to last sim close.
        hb_ts = None
        try:
            hb_row = con.execute(
                "SELECT MAX(ts_ms) ts FROM unlock_snapshots").fetchone()
            hb_ts = hb_row["ts"] if hb_row else None
        except sqlite3.OperationalError:
            card["_hb_failed"] = True
        card["state"], card["state_detail"] = _age_state(
            hb_ts or agg["last_ts"],
            card["n_open"] > 0, now_ms, _STALE_UNLOCK)
        _apply_unlock_readout(card, now_ms)
        return card
    except Exception:  # noqa: BLE001
        return card
    finally:
        con.close()


def _apply_unlock_readout(card: Dict[str, Any], now_ms: int) -> None:
    """Surface the pre-registered readout outcome once the read is due.

    Rule (PREREGISTER_UNLOCK_SHADOW §6): read at n>=15 closed eligible
    events or at 2027-10-14, whichever first; <15 at expiry = INCONCLUSIVE.
    PASS/FAIL themselves need the four §6 criteria (not computed here), so
    when n>=15 the card only says the read is due — never invents a verdict.
    A healthy-but-stale writer keeps its error state; the readout note is
    appended instead of replacing it.
    """
    n = int(card.get("n") or 0)
    n_due = int(card.pop("_n_by_deadline", 0) or 0)
    if now_ms >= _UNLOCK_READOUT_MS:
        # Deadline reached — the preregistered read is frozen by the
        # events that had closed at that instant, nothing later.
        if n_due >= _UNLOCK_N_READOUT:
            card["verdict"] = "por registar"
            card["state_detail"] = (
                f"n {n_due}/{_UNLOCK_N_READOUT} atingido antes do prazo "
                "— leitura §6 por registar")
        else:
            card["verdict"] = "INCONCLUSIVO"
            card["state"] = "verdict"
            card["state_detail"] = (
                f"readout passou em {_fmt_day(_UNLOCK_READOUT_MS)} · "
                f"n {n_due}/{_UNLOCK_N_READOUT} < {_UNLOCK_N_READOUT} → "
                "INCONCLUSIVO (prereg §6)")
        return
    if n >= _UNLOCK_N_READOUT:
        card["verdict"] = "por registar"
        card["state_detail"] = (
            f"n {n}/{_UNLOCK_N_READOUT} atingido — leitura §6 por registar")


def _unlock_detail(now_ms: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {"open": [], "closed": [], "equity": [], "dd": []}
    con = _ro(_RESEARCH / "unlock_shadow.db")
    if con is None:
        return out
    try:
        from src.research.unlock_shadow.spec import (
            NOTIONAL_USD as _UNLOCK_NOTIONAL_USD)
        for e in con.execute(
                "SELECT token, hedge_notional_usd, tok_px_in, btc_px_in,"
                " beta, window_start_ms FROM unlock_sims"
                " WHERE kind='event' AND state='open'").fetchall():
            tok_in = float(e["tok_px_in"] or 0.0)
            out["open"].append({
                "symbol": e["token"], "side": "short/hedge",
                # token leg in units — the dominant leg ($10k notional per
                # the frozen spec); hedge leg exposed alongside
                "size": round(_UNLOCK_NOTIONAL_USD / tok_in, 4) if tok_in else None,
                "notional_usd": _UNLOCK_NOTIONAL_USD,
                "hedge_notional_usd": e["hedge_notional_usd"],
                "beta": e["beta"],
                "entry": e["tok_px_in"],
                "mark": None, "unreal_usd": None,
                "entry_ms": e["window_start_ms"]})
        cum = 0.0
        for e in con.execute(
                "SELECT token, hedge_notional_usd, tok_px_in, tok_px_out,"
                " gross_usd, fees_usd, funding_tok_usd, funding_btc_usd,"
                " net_usd, net_bps, beta, priced_in_ms, priced_out_ms, state"
                " FROM unlock_sims WHERE kind='event'"
                " AND state IN ('closed','invalidated')"
                " ORDER BY priced_out_ms DESC LIMIT 200").fetchall():
            fund = (float(e["funding_tok_usd"] or 0.0)
                    + float(e["funding_btc_usd"] or 0.0))
            tok_in = float(e["tok_px_in"] or 0.0)
            net_bps = float(e["net_bps"]) if e["net_bps"] is not None else None
            out["closed"].append({
                "symbol": e["token"], "side": "short/hedge",
                "size": round(_UNLOCK_NOTIONAL_USD / tok_in, 4) if tok_in else None,
                "notional_usd": _UNLOCK_NOTIONAL_USD,
                "hedge_notional_usd": e["hedge_notional_usd"],
                "beta": e["beta"],
                "entry": e["tok_px_in"],
                "exit": e["tok_px_out"], "pnl_usd": e["net_usd"],
                # net_bps is vs the $10k token notional — direct pct
                "pnl_pct": round(net_bps / 100.0, 4) if net_bps is not None else None,
                "funding_usd": round(fund, 4),
                "fees_usd": e["fees_usd"], "entry_ms": e["priced_in_ms"],
                "exit_ms": e["priced_out_ms"], "reason": e["state"]})
            if e["priced_out_ms"] and e["state"] == "closed":
                cum += float(e["net_usd"] or 0.0)
                out["equity"].append((int(e["priced_out_ms"]), round(cum, 4)))
        out["equity"].sort(key=lambda x: x[0])
        return out
    except Exception:  # noqa: BLE001
        return out
    finally:
        con.close()


# ── Boros locked spread (boros_shadow.db) ─────────────────────────────

def _boros_pooled_margin_base() -> float:
    """Return Boros pooled perp margin base (0.2 * $10,000 = $2,000.0)."""
    try:
        from src.boros_shadow import spec as _bs

        return float(_bs.PERP_CAPITAL_FRAC) * float(_bs.NOTIONAL_USD)
    except Exception:  # noqa: BLE001
        return 2_000.0


def _boros_card(now_ms: int) -> Dict[str, Any]:
    card = _base_card(
        "boros", "Boros locked spread", "shadow",
        prereg_state="in_progress")
    con = _ro(_RESEARCH / "boros_shadow.db")
    if con is None:
        return card
    try:
        open_ids = [
            int(r["id"])
            for r in con.execute(
                "SELECT id FROM boros_trades WHERE state='open'"
            ).fetchall()
        ]
        card["n_open"] = len(open_ids)
        agg = con.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(realized_usd),0) pnl,"
            " AVG(realized_apy_cap) apy, MAX(ts_ms) last_ts"
            " FROM boros_close").fetchone()
        card["n"] = int(agg["c"])
        card["net"] = round(float(agg["pnl"]), 4)
        card["apy"] = (round(float(agg["apy"]) * 100.0, 2)
                       if agg["apy"] is not None else None)
        wr_rows = con.execute(
            "SELECT realized_usd p FROM boros_close").fetchall()
        card["wr"] = _wr([r["p"] for r in wr_rows])
        _mark_apy_reliability(card)
        mk = con.execute(
            "SELECT ts_ms, equity_pooled FROM boros_marks"
            " WHERE equity_pooled IS NOT NULL ORDER BY ts_ms").fetchall()
        series = [(int(m["ts_ms"]), float(m["equity_pooled"])) for m in mk]
        card["equity"] = _downsample(series)
        # equity_pooled = pooled_margin_base ($2,000) + perp uPnL + net funding
        # on that single trade. Sum (equity_pooled - base) across currently
        # OPEN trades instead of subtracting closed realized PnL from raw NAV.
        if open_ids:
            base_usd = _boros_pooled_margin_base()
            unreal_sum = 0.0
            has_mark = False
            for tid in open_ids:
                lm = con.execute(
                    "SELECT equity_pooled FROM boros_marks"
                    " WHERE trade_id=? AND equity_pooled IS NOT NULL"
                    " ORDER BY ts_ms DESC LIMIT 1",
                    (tid,),
                ).fetchone()
                if lm is not None and lm["equity_pooled"] is not None:
                    unreal_sum += float(lm["equity_pooled"]) - base_usd
                    has_mark = True
            card["open_unreal_usd"] = round(unreal_sum, 4) if has_mark else 0.0
        else:
            card["open_unreal_usd"] = 0.0
        last_sign = series[-1][0] if series else agg["last_ts"]
        heartbeat_unreadable = False
        if not open_ids:
            # Marks exist only while a trade is open, so their age says
            # nothing about a flat daemon. It stamps this key at the end
            # of every complete hourly pass, with or without trades.
            try:
                hb = con.execute("SELECT value FROM boros_meta"
                                 " WHERE key='last_pass_hour'").fetchone()
                last_sign = int(hb["value"]) if hb else last_sign
            except (sqlite3.Error, TypeError, ValueError):
                # No proof of life: stay on the marks' age (fails to error,
                # never to healthy) and say so on the card.
                heartbeat_unreadable = True
                logger.debug("boros heartbeat unreadable", exc_info=True)
        card["state"], card["state_detail"] = _age_state(
            last_sign, card["n_open"] > 0, now_ms, _STALE_BOROS)
        if heartbeat_unreadable and card["state"] == "error":
            card["state_detail"] += " · sinal do programa ilegível"
        # 2026-12-18 (Boros API death gap): a stale mark is a frozen
        # snapshot, not a valuation — showing +18.04 fifteen days after
        # the last mark reads as live PnL. While marks are past the
        # freshness window the card drops the number entirely and says
        # since when nothing is marked; normal display resumes on its
        # own once fresh marks land (the staleness condition clears).
        if (card["state"] == "error" and series
                and now_ms - series[-1][0] > _STALE_BOROS):
            if open_ids:
                card["open_unreal_usd"] = None
            card["state_detail"] = (
                f"{card['state_detail']} · sem marcação desde "
                f"{_fmt_day(series[-1][0])}")
        return card
    except Exception:  # noqa: BLE001
        return card
    finally:
        con.close()


def _boros_detail(now_ms: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {"open": [], "closed": [], "equity": [], "dd": []}
    con = _ro(_RESEARCH / "boros_shadow.db")
    if con is None:
        return out
    try:
        base_usd = _boros_pooled_margin_base()
        for t in con.execute(
                "SELECT id, asset, structure, direction, entry_ms,"
                " capital_usd, fixed_bruto, net_apy FROM boros_trades"
                " WHERE state='open'").fetchall():
            last = con.execute(
                "SELECT equity_pooled, funding_usd, ts_ms FROM boros_marks"
                " WHERE trade_id=? ORDER BY ts_ms DESC LIMIT 1",
                (t["id"],)).fetchone()
            unreal_val = (
                round(float(last["equity_pooled"]) - base_usd, 4)
                if last and last["equity_pooled"] is not None
                else None
            )
            out["open"].append({
                "symbol": t["asset"], "side": t["direction"],
                "size": t["capital_usd"], "entry": t["fixed_bruto"],
                "mark": None, "unreal_usd": unreal_val,
                "entry_ms": t["entry_ms"]})
        cum = 0.0
        for e in con.execute(
                "SELECT c.ts_ms, c.reason, c.fixed_usd, c.floating_usd,"
                " c.basis_usd, c.costs_usd, c.realized_usd,"
                " c.realized_apy_cap, t.asset, t.capital_usd, t.entry_ms"
                " FROM boros_close c JOIN boros_trades t"
                " ON t.id=c.trade_id ORDER BY c.ts_ms DESC LIMIT 200"
        ).fetchall():
            out["closed"].append({
                "symbol": e["asset"], "side": "spread",
                "size": e["capital_usd"], "entry": e["basis_usd"],
                "exit": None, "pnl_usd": e["realized_usd"],
                "pnl_pct": e["realized_apy_cap"],
                "funding_usd": e["floating_usd"], "fees_usd": e["costs_usd"],
                "entry_ms": e["entry_ms"], "exit_ms": e["ts_ms"],
                "reason": e["reason"]})
            if e["ts_ms"]:
                cum += float(e["realized_usd"] or 0.0)
                out["equity"].append((int(e["ts_ms"]), round(cum, 4)))
        out["equity"].sort(key=lambda x: x[0])
        marks = con.execute(
            "SELECT ts_ms, equity_pooled FROM boros_marks"
            " WHERE equity_pooled IS NOT NULL ORDER BY ts_ms").fetchall()
        peak = -math.inf
        for m in marks:
            v = float(m["equity_pooled"])
            peak = max(peak, v)
            out["dd"].append((int(m["ts_ms"]),
                              round((v - peak) / peak * 100.0
                                    if peak else 0.0, 4)))
        return out
    except Exception:  # noqa: BLE001
        return out
    finally:
        con.close()


# ── ResidualMomentum forward (resmom_shadow.db) ───────────────────────

_RESMOM_ARMS: Tuple[str, ...] = ("A", "B", "BIN")
# Registered arm = A (HL, prereg 2026-10-28); B is descriptive, BIN is a
# descriptive Binance reference. Only A feeds the card's headline numbers.
_RESMOM_REG_ARM = "A"
# Fixed gross notional per arm — same constant the daemon accounts NAV
# against (src/resmom_shadow/spec.py). Returns must be vs this base: the
# first NAV mark already discounts entry cost.
try:
    from src.resmom_shadow.spec import NOTIONAL_USD as _RESMOM_NOTIONAL
except Exception:  # noqa: BLE001 — spec import must never break the page
    _RESMOM_NOTIONAL = 10_000.0
_RESMOM_ARM_LABEL = {
    "A": "ResMom·A",
    "B": "ResMom·B (desc.)",
    "BIN": "ResMom·BIN (ref.)",
}


def _resmom_arm_label(arm: Any) -> str:
    return _RESMOM_ARM_LABEL.get(str(arm), f"ResMom·{arm}")


def _resmom_card(now_ms: int) -> Dict[str, Any]:
    card = _base_card(
        "resmom", "ResMom forward", "shadow",
        prereg_state="in_progress")
    db = _RESEARCH / "resmom_shadow.db"
    if not db.exists():
        return card
    try:
        from src.resmom_shadow.read import evaluate
        res = evaluate(str(db), now_ms=now_ms)
        card["n"] = res.get("closed_weeks")
        cum = res.get("cum_return")
        if isinstance(cum, (int, float)):
            card["net"] = round(cum * 100.0, 3)
            card["net_unit"] = "pct"
            # dollar figure alongside the pct — the strategies grid is
            # dollar-primary everywhere else and mixed units read as
            # incoherent magnitudes side by side
            card["net_usd"] = round(cum * _RESMOM_NOTIONAL, 4)
        v = res.get("verdict")
        if v and v != "IN_PROGRESS":
            card["prereg_state"] = str(v)
    except Exception:  # noqa: BLE001
        pass
    con = _ro(db)
    if con is None:
        return card
    try:
        arms: Dict[str, Dict[str, Any]] = {}
        nav_by_arm: Dict[str, List[Tuple[int, float]]] = {}
        for arm in _RESMOM_ARMS:
            nav = con.execute(
                "SELECT ts_ms, nav_usd FROM resmom_nav WHERE arm=?"
                " ORDER BY ts_ms", (arm,)).fetchall()
            ser = [(int(m["ts_ms"]), float(m["nav_usd"])) for m in nav]
            nav_by_arm[arm] = ser
            n_open = int(con.execute(
                "SELECT COUNT(*) c FROM resmom_positions"
                " WHERE arm=? AND status='open'", (arm,)).fetchone()["c"])
            wr_rows = con.execute(
                "SELECT pnl_usd p FROM resmom_positions"
                " WHERE arm=? AND status='closed'", (arm,)).fetchall()
            n_reb = int(con.execute(
                "SELECT COUNT(*) c FROM resmom_rebalances WHERE arm=?",
                (arm,)).fetchone()["c"])
            # cum_return is vs the fixed gross NOTIONAL — the first NAV
            # mark already discounts entry cost, so basing the return on
            # it would hide that cost (Devin Review PR#21).
            ret = None
            if ser:
                ret = round(
                    (ser[-1][1] / _RESMOM_NOTIONAL - 1.0) * 100.0, 3)
            arms[arm] = {
                "nav": round(ser[-1][1], 2) if ser else None,
                "cum_return_pct": ret,
                "n_open": n_open,
                "wr": _wr([r["p"] for r in wr_rows]),
                "n_rebalances": n_reb,
                "n_nav": len(ser),
                "registered": arm == _RESMOM_REG_ARM,
            }
        card["arms"] = arms
        series = nav_by_arm[_RESMOM_REG_ARM]
        card["equity"] = _downsample(series)
        card["n_open"] = arms[_RESMOM_REG_ARM]["n_open"]
        card["wr"] = arms[_RESMOM_REG_ARM]["wr"]
        if len(series) >= 2 and series[-1][0] > series[0][0]:
            span = series[-1][0] - series[0][0]
            card["apy"] = round(
                ((series[-1][1] / _RESMOM_NOTIONAL) ** (_MS_YEAR / span)
                 - 1.0) * 100.0, 2)
        # BIN is the prereg's descriptive Binance reference arm — summed
        # up beside (never inside) the registered arm-A headline numbers.
        bin_arm = arms.get("BIN") or {}
        bin_nav_last = bin_arm.get("nav")
        bin_pct = (
            round((float(bin_nav_last) / 10_000.0 - 1.0) * 100.0, 3)
            if bin_nav_last is not None else None
        )
        card["descriptive_bin"] = {
            "arm": "BIN", "n_open": bin_arm.get("n_open", 0),
            "nav_usd": bin_nav_last, "net_pct": bin_pct,
        }

        # A failed primary rebalance is an ops emergency, not a data
        # state — surface it as error regardless of heartbeat freshness
        # (ported from main PR#16; the daemon poisons hb_ts_ms too).
        failed_row = con.execute(
            "SELECT v FROM resmom_meta WHERE k='rebalance_failed_A'"
        ).fetchone()
        if failed_row and failed_row["v"]:
            card["state"] = "error"
            card["state_detail"] = "rebalance A falhou (0 fills)"
            _mark_apy_reliability(card)
            return card
        last_ts = con.execute(
            "SELECT MAX(entry_ms) ts FROM resmom_positions").fetchone()["ts"]
        # Heartbeat: daemon-written hb_ts_ms (poisoned to 0 on failure)
        # when present; freshest nav of ANY arm otherwise. Headline
        # numbers above stay arm-A only.
        hb_row = con.execute(
            "SELECT v FROM resmom_meta WHERE k='hb_ts_ms'"
        ).fetchone()
        hb_meta = (
            int(hb_row["v"])
            if hb_row and str(hb_row["v"]).isdigit() and int(hb_row["v"]) > 0
            else None
        )
        navs_last = [v[-1][0] for v in nav_by_arm.values() if v]
        hb = hb_meta or (max(navs_last) if navs_last else last_ts)
        if hb is None:
            # Newborn shadow (first nav snapshot may lag deploy) — flag as
            # starting, not error.
            card["state"], card["state_detail"] = "no_signal", "a iniciar"
        else:
            card["state"], card["state_detail"] = _age_state(
                hb, card["n_open"] > 0, now_ms, _STALE_RESMOM)
        if bin_arm.get("n_open", 0) > 0 and bin_pct is not None:
            card["state_detail"] = (
                f"{card['state_detail']} · ref BIN (desc): "
                f"{bin_arm['n_open']}p ({bin_pct:+.2f}%)"
            )
        _mark_apy_reliability(card)
        return card
    except Exception:  # noqa: BLE001
        return card
    finally:
        con.close()


def _resmom_detail(now_ms: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "open": [], "closed": [], "equity": [], "dd": [],
        "descriptive_bin": {"open": [], "nav": []},
    }
    con = _ro(_RESEARCH / "resmom_shadow.db")
    if con is None:
        return out
    try:
        for p in con.execute(
                "SELECT arm, symbol, side, weight, qty, entry_px, entry_ms,"
                " funding_usd FROM resmom_positions"
                " WHERE status='open' ORDER BY arm, symbol").fetchall():
            out["open"].append({
                "arm": p["arm"],
                "symbol": p["symbol"], "side": p["side"],
                "size": p["qty"], "entry": p["entry_px"], "mark": None,
                "unreal_usd": p["funding_usd"], "entry_ms": p["entry_ms"]})
        for p in con.execute(
                "SELECT arm, symbol, side, qty, entry_px, exit_px, pnl_usd,"
                " funding_usd, entry_ms, exit_ms, close_reason"
                " FROM resmom_positions WHERE status='closed'"
                " ORDER BY exit_ms DESC LIMIT 200").fetchall():
            out["closed"].append({
                "arm": p["arm"],
                "symbol": p["symbol"], "side": p["side"], "size": p["qty"],
                "entry": p["entry_px"], "exit": p["exit_px"],
                "pnl_usd": p["pnl_usd"], "pnl_pct": None,
                "funding_usd": p["funding_usd"], "fees_usd": None,
                "entry_ms": p["entry_ms"], "exit_ms": p["exit_ms"],
                "reason": p["close_reason"]})
        for p in con.execute(
                "SELECT symbol, side, qty, entry_px, entry_ms, funding_usd"
                " FROM resmom_positions"
                " WHERE arm='BIN' AND status='open'").fetchall():
            out["descriptive_bin"]["open"].append({
                "symbol": p["symbol"], "side": p["side"],
                "size": p["qty"], "entry": p["entry_px"],
                "funding_usd": p["funding_usd"], "entry_ms": p["entry_ms"]})
        bin_nav = con.execute(
            "SELECT ts_ms, nav_usd FROM resmom_nav"
            " WHERE arm='BIN' ORDER BY ts_ms").fetchall()
        out["descriptive_bin"]["nav"] = [
            (int(m["ts_ms"]), float(m["nav_usd"])) for m in bin_nav
        ]
        # Headline equity/drawdown = registered arm A only.
        nav = con.execute(
            "SELECT ts_ms, nav_usd, dd_pct FROM resmom_nav WHERE arm=?"
            " ORDER BY ts_ms", (_RESMOM_REG_ARM,)).fetchall()
        out["equity"] = [(int(m["ts_ms"]), float(m["nav_usd"]))
                         for m in nav]
        out["dd"] = [(int(m["ts_ms"]), float(m["dd_pct"])) for m in nav]
        return out
    except Exception:  # noqa: BLE001
        return out
    finally:
        con.close()


# ── VWAPDeviation iv_gate — engine shadow board (no own ledger) ───────

def _ivgate_card(now_ms: int) -> Dict[str, Any]:
    card = _base_card(
        "ivgate", "VWAP iv_gate", "shadow", prereg_state="confirm")
    con = None
    try:
        import json as _json
        con = _ro(_RESEARCH / "hyperliquid.db")
        boards: Dict[str, Any] = {}
        batch_ts = None
        if con is not None:
            try:
                row = con.execute(
                    "SELECT MAX(evaluated_at_ms) AS ts "
                    "FROM shadow_outcome_scoreboards").fetchone()
                batch_ts = (int(row["ts"]) if row and row["ts"] is not None
                            else None)
                if batch_ts is not None:
                    for r in con.execute(
                            "SELECT metrics_json FROM "
                            "shadow_outcome_scoreboards WHERE "
                            "evaluated_at_ms = ?", (batch_ts,)):
                        try:
                            d = _json.loads(r["metrics_json"])
                        except Exception:  # noqa: BLE001
                            continue
                        boards[f"{d.get('strategy')}::{d.get('variant')}"] = d
            except Exception:  # noqa: BLE001 — table may not exist
                pass
        board = None
        if isinstance(boards, dict):
            # The card is the VWAPDeviation iv_gate confirm variant —
            # prefer a strategy=VWAPDeviation iv_gate board; fall back to
            # any iv_gate board only if VWAP's is absent.
            for want_vwap in (True, False):
                for k, v in boards.items():
                    if not isinstance(v, dict):
                        continue
                    name = f"{v.get('strategy','')}#{v.get('variant','')}"
                    if "iv_gate" not in (k + name):
                        continue
                    if want_vwap and "VWAP" not in str(v.get("strategy")):
                        continue
                    board = v
                    break
                if board:
                    break
        if con is None:
            card["state"], card["state_detail"] = (
                "error", "sem dados (research DB ausente)")
            return card
        if board:
            # `sealed` is only present in to_dict() for confirmation boards
            # (shadow_outcome_evaluator.StrategyScoreboard.to_dict): an
            # absent key means "not a sealed board", NOT sealed.
            sealed = bool(board.get("sealed", False)) and not board.get(
                "confirmation_expired")
            card["sealed"] = sealed
            if sealed:
                card["prereg_state"] = "SEALED"
            # n = independent outcomes (the gate's n). Fall back to
            # n_evaluated only when n_independent is absent - a real 0 stays 0.
            n_ind = board.get("n_independent")
            card["n"] = n_ind if n_ind is not None else board.get(
                "n_evaluated")
            min_indep = board.get("confirmation_min_indep")
            if min_indep:
                card["n_readout"] = min_indep
            card["net_unit"] = "pct"
            if sealed:
                # A sealed board deliberately leaves every metric at its
                # dataclass default (0.0) - build_scoreboard returns early.
                # Those zeros are "not computed", not "0% WR / 0% net":
                # show "-" instead of fabricating a result.
                card["net"], card["wr"] = None, None
            else:
                card["net"] = board.get("net_hypothetical_pnl_pct")
                card["wr"] = (round(board["win_rate"] * 100.0, 1)
                              if board.get("win_rate") is not None
                              else None)
            detail = (board.get("evaluated_ms")
                      or board.get("batch_ms") or batch_ts)
            card["data_ms"] = detail
            card["readout_ms"] = board.get("confirmation_expiry_ms")
            card["state"], card["state_detail"] = _age_state(
                detail, False, now_ms, _STALE_IVGATE)
            if detail is not None and now_ms - detail > _STALE_IVGATE:
                # Explicit "stale" with the data date - never a silent
                # "sem sinal" for a board nobody is refreshing.
                card["state"] = "stale"
                card["state_detail"] = (
                    f"dados de {_fmt_day(detail)} "
                    f"(há {int((now_ms - detail) / _MS_DAY)}d) — "
                    "research DB sem escritas")
            elif sealed:
                card["state_detail"] += (
                    f" · métricas seladas até n≥{min_indep}"
                    if min_indep else " · métricas seladas")
            return card
        card["state"], card["state_detail"] = "no_signal", "sem board"
        return card
    except Exception:  # noqa: BLE001
        return card
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:  # noqa: BLE001
                pass


def _ivgate_detail(now_ms: int) -> Dict[str, Any]:
    return {"open": [], "closed": [], "equity": [], "dd": []}


# -- FundCarry - HISTORICAL backtest (not paper) --------------------------

_FC_VERDICT_BADGE = {
    "PASS": ("badge-green", "PASS"),
    "PASS-provisório": ("badge-yellow", "PASS-provisório"),
    "KILL (C)": ("badge-red", "KILL (C)"),
    "INCONCLUSIVO": ("badge-dim", "INCONCLUSIVO"),
}


def _fc_norm_verdict(raw: Any) -> Optional[str]:
    if raw is None or not str(raw).strip():
        return None
    v = str(raw).strip().lower().replace("ó", "o").replace("í", "i")
    if v.startswith("pass") and "provis" in v:
        return "PASS-provisório"
    if v.startswith("pass"):
        return "PASS"
    if v.startswith("kill"):
        return "KILL (C)"
    if v.startswith("inconcl"):
        return "INCONCLUSIVO"
    return str(raw).strip()


def _fc_get(d: Any, *path: str) -> Any:
    for k in path:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _fc_num(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _fc_first(d: Dict[str, Any], *paths: Tuple[str, ...]) -> Any:
    for p in paths:
        v = _fc_get(d, *p)
        if v is not None:
            return v
    return None


def _fc_week_ts(w: Dict[str, Any]) -> Optional[int]:
    """Weekly-row timestamp. Weekly pnl is realized at the week's CLOSE,
    so week_ms/date (the entry Monday) are shifted +7d — otherwise the
    last curve point is dated a week before the actual exit."""
    try:
        ts = w.get("ts_ms")
        if ts is not None:
            return int(ts)
        ts = w.get("week_ms")
        if ts is not None:
            return int(ts) + 7 * _MS_DAY
        return (int(datetime.strptime(str(w.get("date")), "%Y-%m-%d")
                   .replace(tzinfo=timezone.utc).timestamp() * 1000)
                + 7 * _MS_DAY)
    except (TypeError, ValueError):
        return None


def _fc_equity(res: Dict[str, Any]) -> List[Tuple[int, float]]:
    """Cumulative net USD series: explicit `equity` [[ts_ms, v], ...] if
    present, else cumulative sum of `weekly[].pnl_usd` keyed by `date`."""
    out: List[Tuple[int, float]] = []
    eq = res.get("equity")
    if isinstance(eq, list):
        for pt in eq:
            try:
                out.append((int(pt[0]), float(pt[1])))
            except (TypeError, ValueError, IndexError, KeyError):
                continue
        if out:
            return _downsample(out)
    cum = 0.0
    for w in res.get("weekly") or []:
        if not isinstance(w, dict):
            continue
        pnl = _fc_num(w.get("pnl_usd"))
        ts = _fc_week_ts(w)
        if pnl is None or ts is None:
            continue
        cum += pnl
        out.append((ts, round(cum, 4)))
    return _downsample(out)


def _fc_dd(res: Dict[str, Any]) -> List[Tuple[int, float]]:
    """Drawdown series in percentage points, rebuilt from weekly
    compounded returns — the same convention the artifact uses for
    `max_drawdown` (nav *= 1+ret, drop vs running peak), so the series
    minimum equals the artifact's value."""
    nav = 1.0
    peak = 1.0
    out: List[Tuple[int, float]] = []
    for w in res.get("weekly") or []:
        if not isinstance(w, dict):
            continue
        r = _fc_num(w.get("ret"))
        ts = _fc_week_ts(w)
        if r is None or ts is None:
            continue
        nav *= 1.0 + r
        peak = max(peak, nav)
        out.append((ts, round((nav / peak - 1.0) * 100.0, 4)))
    if not out:
        return out
    ds = _downsample(out)
    # The modal shows min(dd) as the max drawdown — stride downsampling
    # can drop the true trough, so re-insert it if it was decimated.
    argmin = min(range(len(out)), key=lambda i: out[i][1])
    if out[argmin] not in ds:
        pos = next((i for i, p in enumerate(ds)
                    if p[0] > out[argmin][0]), len(ds))
        ds.insert(pos, out[argmin])
    return ds


def _fundcarry_result() -> Tuple[str, Optional[Dict[str, Any]]]:
    """('missing'|'unreadable'|'ok', parsed JSON)."""
    if not _FUNDCARRY_JSON.exists():
        return "missing", None
    try:
        res = json.loads(_FUNDCARRY_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unreadable", None
    return ("ok", res) if isinstance(res, dict) else ("unreadable", None)


def _fundcarry_card(now_ms: int) -> Dict[str, Any]:
    """FundCarry Phase 1 historical card (kind="historical").

    Reads ``data/backtests/fundcarry/phase1_result.json`` defensively.
    Keys looked up (first hit wins, every one optional -> shown as "-"):
      verdict                         PASS | PASS-provisorio | KILL (C) |
                                      INCONCLUSIVO (accent/case tolerant)
      decomposition_usd.net | net_usd net cumulative PnL (USD)
      cum_return                      fraction (0.12 = +12%), fallback net
      sharpe                          annualised Sharpe
      sign_flip.n_pos / sign_flip.K   positive windows / K  (also n_pos, K)
      sign_flip.p | sign_flip_p       sign-flip p-value
      nulls.real_percentile | null_percentile   percentile vs null Sharpes
      ex_top3.pnl_ex_top3_usd | pnl_ex_top3_usd PnL excluding top-3
      equity [[ts_ms, usd]] | weekly[{date|ts_ms, pnl_usd}]  equity curve
      max_drawdown                    fraction (optional)
    Never touches paper ledgers; the card is flagged as not paper.
    """
    card = _base_card("fundcarry", "FundCarry", "historical",
                      prereg_state="HISTÓRICO (backtest) — não é paper")
    status, res = _fundcarry_result()
    if status == "missing":
        card["state"] = "testing"
        card["state_detail"] = "a testar — Fase 1 histórica em curso"
        card["badge"] = ["badge-blue", "a testar"]
        return card
    if res is None:
        card["state"], card["state_detail"] = (
            "error", "phase1_result.json ilegível")
        return card
    verdict = _fc_norm_verdict(res.get("verdict"))
    net_usd = _fc_num(_fc_first(res, ("decomposition_usd", "net"),
                                ("net_usd",), ("net_pnl_usd",)))
    cum = _fc_num(res.get("cum_return"))
    n_pos = _fc_first(res, ("sign_flip", "n_pos"), ("n_pos",))
    k = _fc_first(res, ("sign_flip", "K"), ("K",))
    mdd = _fc_num(res.get("max_drawdown"))
    hist = {
        "verdict": verdict,
        "net_usd": net_usd,
        "cum_return_pct": round(cum * 100.0, 2) if cum is not None else None,
        "sharpe": _fc_num(res.get("sharpe")),
        "windows_pos": int(n_pos) if _fc_num(n_pos) is not None else None,
        "windows_k": int(k) if _fc_num(k) is not None else None,
        "signflip_p": _fc_num(_fc_first(res, ("sign_flip", "p"),
                                        ("sign_flip_p",))),
        "null_percentile": _fc_num(_fc_first(
            res, ("nulls", "real_percentile"), ("null_percentile",))),
        "pnl_ex_top3_usd": _fc_num(_fc_first(
            res, ("ex_top3", "pnl_ex_top3_usd"), ("pnl_ex_top3_usd",))),
        "max_drawdown_pct": round(mdd * 100.0, 2) if mdd is not None else None,
    }
    card["hist"] = hist
    if net_usd is not None:
        card["net"], card["net_unit"] = round(net_usd, 2), "usd"
    elif hist["cum_return_pct"] is not None:
        card["net"], card["net_unit"] = hist["cum_return_pct"], "pct"
    card["n"] = hist["windows_k"]
    card["equity"] = _fc_equity(res)
    card["state"] = "historical"
    card["badge"] = list(_FC_VERDICT_BADGE.get(
        verdict or "", ("badge-dim", verdict or "sem veredicto")))
    card["state_detail"] = (verdict or "sem veredicto") + " · backtest histórico"
    return card


def _fundcarry_detail(now_ms: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {"open": [], "closed": [], "equity": [], "dd": []}
    _status, res = _fundcarry_result()
    if res is not None:
        out["equity"] = _fc_equity(res)
        out["dd"] = _fc_dd(res)
    return out


# ── assembly ──────────────────────────────────────────────────────────

_CARDS = {
    "jev": _jev_card, "carry": _carry_card, "unlock": _unlock_card,
    "boros": _boros_card, "resmom": _resmom_card, "ivgate": _ivgate_card,
    "fundcarry": _fundcarry_card,
}
_DETAILS = {
    "jev": _jev_detail, "carry": _carry_detail, "unlock": _unlock_detail,
    "boros": _boros_detail, "resmom": _resmom_detail,
    "ivgate": _ivgate_detail, "fundcarry": _fundcarry_detail,
}


# Last-good card cache: a transient writer lock or a mid-write snapshot
# blanks a whole card build. Serve the previous good card (flagged) for a
# few minutes instead of flashing "error" on a healthy daemon.
_LAST_GOOD: Dict[str, Tuple[int, Dict[str, Any]]] = {}
_LAST_GOOD_MS = 15 * 60_000


def _card_or_last_good(sid: str, now_ms: int) -> Dict[str, Any]:
    try:
        card = _CARDS[sid](now_ms)
    except Exception as exc:  # noqa: BLE001 — degrade, never 500
        logger.debug("paper_trades card %s failed: %s", sid, exc)
        card = _base_card(sid, sid, "shadow")
    _mark_apy_reliability(card)
    hb_failed = bool(card.pop("_hb_failed", False))
    build_failed = card.get("state") == "error" and card.get(
        "state_detail") in ("", "sem dados")
    if hb_failed or build_failed:
        # Transient build/heartbeat failure — serve the previous good
        # card rather than a misleading error badge.
        prev = _LAST_GOOD.get(sid)
        if prev and (now_ms - prev[0]) < _LAST_GOOD_MS:
            old = dict(prev[1])
            old["state_detail"] = (
                (old.get("state_detail") or "") + " · cache")
            return old
    else:
        _LAST_GOOD[sid] = (now_ms, card)
    return card


# Card id -> canonical paper_ledger row id. n_readout/readout_ms come
# from that layer (single source for the registered numbers) — never
# hardcode them per card.
_LEDGER_ID = {
    "jev": "JevJudge::experiment",
    "carry": "CarryA1::shadow",
    "unlock": "UnlockShort::shadow",
    "boros": "BorosLockedSpread::shadow",
    "resmom": "ResidualMomentum::forward",
}


def _is_sealed(prereg_state: Optional[str]) -> bool:
    """Factual prereg seal flag — surfaced on the card for context; the
    owner decided the dashboard shows all metrics regardless."""
    return "seal" in str(prereg_state or "").lower() or "selad" in str(
        prereg_state or "").lower()


def _waiting_text(sid: str, card: Dict[str, Any]) -> Optional[str]:
    """One plain sentence: why the study moves slowly and what it awaits.

    Counts and registered rules only — never a reading of the results.
    """
    if card.get("state") in ("closed", "verdict", "historical"):
        return None
    n, target = card.get("n") or 0, card.get("n_readout")
    if not target:
        return None
    if sid == "carry":
        return f"o gráfico só conta posições fechadas: {n} de {target}"
    if sid == "unlock":
        return f"só actua em grandes desbloqueios de tokens: {n} de {target}"
    if sid == "boros":
        return ("procura de hora a hora um spread que renda 8%/ano: "
                f"{n} de {target} posições fechadas")
    if sid == "resmom":
        return f"troca posições uma vez por semana: {n} de {target} semanas"
    if sid == "ivgate" and card.get("sealed"):
        return f"resultado escondido até {target} sinais: tem {n}"
    return None


def build_strategies_payload(now_ms: Optional[int] = None
                             ) -> Dict[str, Any]:
    now = now_ms or int(time.time() * 1000)
    ledger: Dict[str, Dict[str, Any]] = {}
    try:
        from src.research.paper_ledger import build_paper_ledger_payload
        for r in build_paper_ledger_payload().get("rows", []):
            if isinstance(r, dict) and r.get("id"):
                ledger[str(r["id"])] = r
    except Exception:  # noqa: BLE001 — cards still render without it
        pass
    rows = []
    for sid in STRATEGY_IDS:
        card = _card_or_last_good(sid, now)
        lr = ledger.get(_LEDGER_ID.get(sid, ""))
        if lr:
            if lr.get("n_readout") is not None:
                card["n_readout"] = lr["n_readout"]
            if lr.get("readout_ms") is not None:
                card["readout_ms"] = lr["readout_ms"]
            if lr.get("prereg_state"):
                card["prereg_state"] = lr["prereg_state"]
        if _is_sealed(card.get("prereg_state")):
            card["sealed"] = True
        card["waiting"] = _waiting_text(sid, card)
        rows.append(card)
    # Terminal Liquidate.Fun models join the generic Encerradas section.
    # Active rows stay out of this grid because Phase 4 renders them in the
    # dedicated "Liquidate.Fun · modelos" panel instead.
    try:
        for lf in build_liquidatefun_models_payload(now).get("rows", []):
            if not lf.get("terminal"):
                continue
            closed = dict(lf)
            closed["state"] = "closed"
            rows.append(closed)
    except Exception:  # noqa: BLE001 — LF panel degrades independently
        pass
    return {"rows": rows, "generated_ms": now}


def _ledger_row_for(sid: str) -> Optional[Dict[str, Any]]:
    try:
        from src.research.paper_ledger import build_paper_ledger_payload
        lid = _LEDGER_ID.get(sid)
        for r in build_paper_ledger_payload().get("rows", []):
            if r.get("id") == lid:
                return r
    except Exception:  # noqa: BLE001
        pass
    return None


def build_strategy_detail(sid: str,
                          now_ms: Optional[int] = None) -> Dict[str, Any]:
    now = now_ms or int(time.time() * 1000)
    fn = _DETAILS.get(sid)
    if fn is None:
        return {"error": f"unknown strategy id {sid!r}"}
    try:
        out = fn(now)
        out["id"] = sid
        out["generated_ms"] = now
        if sid == "ivgate":
            out["sealed"] = True
        else:
            lr = _ledger_row_for(sid)
            if lr and _is_sealed(lr.get("prereg_state")):
                out["sealed"] = True
        return out
    except Exception as exc:  # noqa: BLE001
        return {"id": sid, "error": str(exc)[:200],
                "open": [], "closed": [], "equity": [], "dd": []}


def build_trades_feed(limit: int = 60,
                      now_ms: Optional[int] = None) -> List[Dict[str, Any]]:
    """Merged closed-trade feed across every ledger, newest first."""
    now = now_ms or int(time.time() * 1000)
    feed: List[Dict[str, Any]] = []

    def push(rows: List[Dict[str, Any]]) -> None:
        feed.extend(rows)

    try:
        d = _jev_detail(now)
        push([{**t, "strat": "JevJudge"} for t in d["closed"]])
    except Exception:  # noqa: BLE001
        pass
    try:
        d = _carry_detail(now)
        push([{**t, "strat": "CarryA1"} for t in d["closed"]])
    except Exception:  # noqa: BLE001
        pass
    try:
        d = _unlock_detail(now)
        push([{**t, "strat": "UnlockShort"} for t in d["closed"]])
    except Exception:  # noqa: BLE001
        pass
    try:
        d = _boros_detail(now)
        push([{**t, "strat": "Boros"} for t in d["closed"]])
    except Exception:  # noqa: BLE001
        pass
    try:
        d = _resmom_detail(now)
        push([{**t, "strat": _resmom_arm_label(t.get("arm"))}
              for t in d["closed"]])
    except Exception:  # noqa: BLE001
        pass
    try:
        for model in _LF_MODEL_ORDER:
            d = _lf_detail_model(model, now)
            push([{**t, "strat": f"LF-{model}"} for t in d["closed"]])
    except Exception:  # noqa: BLE001
        pass

    feed.sort(key=lambda t: t.get("exit_ms") or 0, reverse=True)
    feed = _collapse_rebalance_batches(feed)
    return feed[:max(1, int(limit))]


def _collapse_rebalance_batches(rows: List[Dict[str, Any]]
                                ) -> List[Dict[str, Any]]:
    """Group same-batch rebalance spam into one expandable row.

    ResMom rebalances its whole alt basket in a single daily batch —
    in production 44 of the last 60 feed rows were two such batches,
    drowning every other strategy's trades. Rows sharing (strat, reason
    "rebalance", hour bucket) collapse into one row with summed pnl and
    the individual legs embedded for expansion. Batches smaller than 3
    rows are honest as-is and stay individual; non-rebalance rows are
    never grouped. The group sits at the position of its newest leg.
    """
    batches: Dict[Tuple[Any, int], List[Dict[str, Any]]] = {}
    for t in rows:
        if t.get("reason") == "rebalance" and t.get("exit_ms"):
            key = (t.get("strat"), int(t["exit_ms"]) // 3_600_000)
            batches.setdefault(key, []).append(t)
    grouped = {k for k, v in batches.items() if len(v) >= 3}
    if not grouped:
        return rows
    out: List[Dict[str, Any]] = []
    emitted: set = set()
    for t in rows:
        key = None
        if t.get("reason") == "rebalance" and t.get("exit_ms"):
            key = (t.get("strat"), int(t["exit_ms"]) // 3_600_000)
        if key is None or key not in grouped:
            out.append(t)
            continue
        if key in emitted:
            continue
        emitted.add(key)
        members = sorted(batches[key],
                         key=lambda m: float(m.get("pnl_usd") or 0.0))
        pnl = sum(float(m.get("pnl_usd") or 0.0) for m in members)
        fund_vals = [m.get("funding_usd") for m in members]
        fund = (round(sum(float(f) for f in fund_vals), 6)
                if all(f is not None for f in fund_vals) else None)
        entries = [int(m["entry_ms"]) for m in members if m.get("entry_ms")]
        out.append({
            "strat": members[0].get("strat"),
            "symbol": None, "side": None,
            "size": None, "entry": None, "exit": None,
            "pnl_usd": round(pnl, 6), "pnl_pct": None,
            "funding_usd": fund, "fees_usd": None,
            "entry_ms": min(entries) if entries else None,
            "exit_ms": max(int(m["exit_ms"]) for m in members),
            "reason": "rebalance",
            "grouped": True, "n_legs": len(members),
            "legs": [{
                "symbol": m.get("symbol"), "side": m.get("side"),
                "size": m.get("size"), "entry": m.get("entry"),
                "exit": m.get("exit"), "pnl_usd": m.get("pnl_usd"),
            } for m in members],
        })
    return out


# ── Liquidate.Fun · modelos M1–M3 — paper experiment dashboard ──────────
#
# Phase 4 read-only layer. paper.db is owned by the paper daemon; this code
# only opens it mode=ro. recorder.db is additionally read mode=ro solely for
# the freshest recorded HL mids, so open-position unrealized PnL is marked
# from the same reproducible input the daemon uses — never from a live API.

_LF_MODEL_ORDER: Tuple[str, ...] = ("M1", "M2", "M3", "M4", "M5", "M6")
_LF_STALE_MS = 15 * 60_000


def _lf_db_disk_bytes(db_path: Path) -> Optional[int]:
    """Current SQLite disk footprint (db + WAL), or None when unreadable.

    WAL bytes matter: with journal_mode=WAL most recent rows can be absent
    from the main file for long stretches, so measuring only the main file
    reproduces the underestimated MB/dia seen in production.
    """
    total = 0
    seen = False
    for suffix in ("", "-wal"):
        p = Path(str(db_path) + suffix)
        try:
            if p.exists():
                total += p.stat().st_size
                seen = True
        except OSError:
            pass
    return total if seen else None


def _lf_latest_marks() -> Dict[str, Dict[str, Any]]:
    """Freshest ok HL mids recorded by the recorder, keyed by coin."""
    out: Dict[str, Dict[str, Any]] = {}
    con = _ro(_LF_DIR / "recorder.db", timeout=2.0)
    if con is None:
        return out
    try:
        for coin in _LF_COIN_ORDER:
            try:
                row = con.execute(
                    "SELECT ts_fetch_ms, mid FROM hl_mids"
                    " WHERE coin=? AND ok=1 AND mid IS NOT NULL"
                    " ORDER BY ts_fetch_ms DESC LIMIT 1", (coin,)).fetchone()
            except Exception:  # noqa: BLE001 — missing table in old/synthetic DBs
                row = None
            if row and row["mid"] is not None:
                out[coin] = {"mid": float(row["mid"]),
                             "ts_ms": int(row["ts_fetch_ms"])}
    finally:
        con.close()
    return out


def _lf_gross_unreal(side: str, qty: float, entry: float, mark: float) -> float:
    return (mark - entry) * qty if side == "long" else (entry - mark) * qty


def _lf_n_indep_rows(trades: List[Dict[str, Any]]) -> int:
    counted = 0
    last_exit_by_symbol: Dict[str, int] = {}
    for t in sorted(trades, key=lambda x: int(x["entry_ts_ms"])):
        sym = str(t["symbol"])
        prev_exit = last_exit_by_symbol.get(sym)
        if prev_exit is not None and int(t["entry_ts_ms"]) < prev_exit:
            continue
        counted += 1
        last_exit_by_symbol[sym] = max(int(t["exit_ts_ms"]), prev_exit or 0)
    return counted


def _lf_pf_rows(trades: List[Dict[str, Any]]) -> Optional[float]:
    wins = sum(float(t["pnl_net_usd"]) for t in trades
               if float(t["pnl_net_usd"]) > 0)
    losses = sum(float(t["pnl_net_usd"]) for t in trades
                 if float(t["pnl_net_usd"]) < 0)
    if losses == 0:
        return None
    return wins / abs(losses)


def _lf_overlap_clusters(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Read-only copy of the ledger's §4 cross-symbol overlap diagnostic."""
    if not trades:
        return {"clusters": 0, "trades_in_clusters": 0}
    events = sorted((int(t["entry_ts_ms"]), int(t["exit_ts_ms"]),
                     str(t["symbol"]), int(t["id"])) for t in trades)
    clusters: List[List[tuple]] = []
    cur_end = events[0][1]
    cur: List[tuple] = [events[0]]
    for e in events[1:]:
        if e[0] <= cur_end:
            cur.append(e)
            cur_end = max(cur_end, e[1])
        else:
            clusters.append(cur)
            cur = [e]
            cur_end = e[1]
    clusters.append(cur)
    multi = [c for c in clusters if len(c) > 1 and len({e[2] for e in c}) > 1]
    return {"clusters": len(multi),
            "trades_in_clusters": sum(len(c) for c in multi)}


def _lf_latest_write_ms(con: sqlite3.Connection, model: str) -> Optional[int]:
    candidates: List[int] = []
    queries = (
        ("SELECT MAX(ts_ms) FROM lf_nav WHERE model=?", (model,)),
        ("SELECT MAX(ts_ms) FROM lf_decisions WHERE model=?", (model,)),
        ("SELECT MAX(last_eval_ts_ms) FROM lf_positions WHERE model=?", (model,)),
        ("SELECT MAX(exit_ts_ms) FROM lf_trades WHERE model=?", (model,)),
    )
    for sql, args in queries:
        try:
            row = con.execute(sql, args).fetchone()
            if row and row[0] is not None:
                candidates.append(int(row[0]))
        except sqlite3.Error:
            pass
    return max(candidates) if candidates else None


def _lf_decisions_24h(rows: List[sqlite3.Row]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "total": 0, "signals": 0, "entries": 0, "holds": 0,
        "no_entry": 0, "not_decided": 0, "causes": {},
    }
    causes: Dict[str, int] = {}
    for r in rows:
        decision = str(r["decision"] or "")
        cause = r["cause"]
        dry = bool(r["dry"])
        out["total"] += 1
        if decision in ("long", "short"):
            out["signals"] += 1
            if not dry and not cause:
                out["entries"] += 1
        elif decision == "hold":
            out["holds"] += 1
        elif decision == "no_entry":
            out["no_entry"] += 1
        elif decision == "not_decided":
            out["not_decided"] += 1
        key: Optional[str]
        if cause == "dry_gate":
            key = "dry"
        elif cause:
            key = str(cause)
        elif dry:
            key = "dry"
        else:
            key = None
        if key:
            causes[key] = causes.get(key, 0) + 1
    out["causes"] = dict(sorted(causes.items()))
    return out


def _lf_agent_stats(con: sqlite3.Connection, now_ms: int) -> Dict[str, Any]:
    """Read-only M4 Marin accounting for the model card.

    Percent wait is computed over rows where Marin actually returned a valid
    decision; transport/input failures are reported separately as
    not_decided, so the two percentages are not forced to sum to 100.
    """
    out: Dict[str, Any] = {
        "available": False, "rows_24h": 0, "not_decided_24h": 0,
        "not_decided_pct": None, "wait_pct": None,
        "confidence_distribution": {"0.0-0.2": 0, "0.2-0.4": 0,
                                     "0.4-0.6": 0, "0.6-0.8": 0,
                                     "0.8-1.0": 0, "n": 0},
        "agent_version": None, "agent_version_short": None,
        "cost_today_usd": 0.0, "cost_total_usd": 0.0,
        "tokens_in_24h": 0, "tokens_out_24h": 0,
        "last_decision_ms": None, "last_reasons": {},
        "failure_causes_24h": {}, "avg_input_compressed_bytes": None,
    }
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM lf_agent_decisions WHERE ts_ms>=?"
            " ORDER BY ts_ms DESC", (now_ms - _MS_DAY,)).fetchall()]
    except sqlite3.Error:
        return out
    try:
        total_row = con.execute(
            "SELECT COALESCE(SUM(cost_usd),0) AS c FROM lf_agent_decisions").fetchone()
        out["cost_total_usd"] = round(float(total_row["c"] or 0.0), 8)
        day = datetime.fromtimestamp(now_ms / 1000, timezone.utc).strftime("%Y-%m-%d")
        day_row = con.execute(
            "SELECT COALESCE(SUM(cost_usd),0) AS c FROM lf_agent_decisions WHERE day=?",
            (day,)).fetchone()
        out["cost_today_usd"] = round(float(day_row["c"] or 0.0), 8)
    except sqlite3.Error:
        pass
    if not rows:
        return out

    out["available"] = True
    out["rows_24h"] = len(rows)
    out["not_decided_24h"] = sum(1 for r in rows if r["decision_status"] == "not_decided")
    out["not_decided_pct"] = round(100.0 * out["not_decided_24h"] / len(rows), 1)
    out["last_decision_ms"] = int(rows[0]["ts_ms"])
    out["agent_version"] = rows[0]["agent_version"]
    out["agent_version_short"] = str(rows[0]["agent_version"])[:12]
    comp = [int(r["input_zlib"] is not None and len(r["input_zlib"]) or 0) for r in rows]
    if comp:
        out["avg_input_compressed_bytes"] = round(sum(comp) / len(comp), 1)
    out["tokens_in_24h"] = sum(int(r["tokens_in"] or 0) for r in rows)
    out["tokens_out_24h"] = sum(int(r["tokens_out"] or 0) for r in rows)

    causes: Dict[str, int] = {}
    decided_actions = 0
    waits = 0
    dist = out["confidence_distribution"]
    last_reasons: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        if r["decision_status"] == "not_decided":
            key = str(r["cause"] or "not_decided").split(":", 1)[0]
            causes[key] = causes.get(key, 0) + 1
        try:
            actions = json.loads(r["final_actions_json"] or "{}")
        except Exception:
            actions = {}
        if not isinstance(actions, dict):
            continue
        if r["decision_status"] == "decided":
            decided_actions += len(actions)
        for coin in _LF_COIN_ORDER:
            item = actions.get(coin)
            if not isinstance(item, dict):
                continue
            if r["decision_status"] == "decided" and item.get("action") == "wait":
                waits += 1
            conf = item.get("model_confidence")
            if not isinstance(conf, (int, float)):
                conf = item.get("confidence")
            if r["decision_status"] == "decided" and isinstance(conf, (int, float)):
                c = max(0.0, min(1.0, float(conf)))
                if c < 0.2:
                    bucket = "0.0-0.2"
                elif c < 0.4:
                    bucket = "0.2-0.4"
                elif c < 0.6:
                    bucket = "0.4-0.6"
                elif c < 0.8:
                    bucket = "0.6-0.8"
                else:
                    bucket = "0.8-1.0"
                dist[bucket] += 1
                dist["n"] += 1
            reason_text = item.get("reason")
            is_model_written = (
                r["decision_status"] == "decided"
                and isinstance(reason_text, str)
                and reason_text.strip()
                and not reason_text.startswith("wait forced by validation:"))
            if coin not in last_reasons and is_model_written:
                last_reasons[coin] = {
                    "reason": reason_text,
                    "action": item.get("action"),
                    "confidence": item.get("confidence"),
                    "ts_ms": int(r["ts_ms"]),
                }
    if decided_actions:
        out["wait_pct"] = round(100.0 * waits / decided_actions, 1)
    out["failure_causes_24h"] = causes
    out["last_reasons"] = last_reasons
    return out


def _lf_experiment_window() -> Dict[str, Any]:
    """Emenda 2 window presentation from experiment_start.json.

    The card is explicit about the contracted calendar, never the pre-
    Emenda-2 90-day clock. Absent/unparseable endpoints degrade to
    ``janela por fixar`` — nothing is invented.
    """
    from src.research.liquidatefun.models import parse_window_end_ms

    path = _LF_DIR / "experiment_start.json"
    start_ms = end_ms = None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        raw = None
    if isinstance(raw, dict):
        start_ms = parse_window_end_ms(raw.get("start_date"))
        end_ms = parse_window_end_ms(raw.get("window_end"))
    def _iso_day(ts_ms: Optional[int]) -> Optional[str]:
        if ts_ms is None:
            return None
        return datetime.fromtimestamp(ts_ms / 1000, timezone.utc).strftime("%Y-%m-%d")
    start_day = _iso_day(start_ms)
    end_day = _iso_day(end_ms)
    if start_day and end_day:
        label = f"{start_day} → {end_day}"
    elif end_day:
        label = f"início por fixar → {end_day}"
    elif start_day:
        label = f"{start_day} → fim por fixar"
    else:
        label = "janela por fixar"
    total_days = None
    if start_ms is not None and end_ms is not None and end_ms > start_ms:
        total_days = int(round((end_ms - start_ms) / _MS_DAY))
    return {"window_start_ms": start_ms, "window_end_ms": end_ms,
            "window_label": label, "window_total_days": total_days}


def _json_safe_nonfinite(value: Any) -> Any:
    """Make non-finite benchmark floats transportable as explicit strings.

    PF can legitimately be +inf (a lossless book — central to the B2 control).
    SQLite evidence keeps the Python numeric value; the dashboard payload must
    not depend on non-standard JSON ``Infinity`` literals reaching the browser.
    """
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "nan"
        return "inf" if value > 0 else "-inf"
    if isinstance(value, dict):
        return {k: _json_safe_nonfinite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe_nonfinite(v) for v in value]
    return value


def _lf_latest_benchmark(con: sqlite3.Connection, model: str) -> Optional[Dict[str, Any]]:
    """Newest immutable B1/B2 benchmark evidence row for one model."""
    try:
        row = con.execute(
            "SELECT ts_ms, result_json FROM lf_benchmarks WHERE model=?"
            " ORDER BY ts_ms DESC, id DESC LIMIT 1", (model,)).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        result = json.loads(row["result_json"])
    except Exception:
        return None
    if not isinstance(result, dict):
        return None
    out = dict(result)
    out["ts_ms"] = int(row["ts_ms"])
    return _json_safe_nonfinite(out)


# A model is flagged when a coin's latest decision rounds ALL failed: at least
# this many in a row AND at least this long. Isolated misses are normal (one
# late candle); the 2026-12-26 outage left M4 undecided for 92 of 96 rounds
# because the provider returned HTTP 200 with a required field missing.
_LF_FAIL_MIN_ROUNDS = 3
_LF_FAIL_MIN_MS = 30 * 60_000
_LF_FAIL_LOOKBACK_MS = 2 * _MS_DAY


def _lf_failing_streak(con: sqlite3.Connection, model: str,
                       now_ms: int) -> Optional[Dict[str, Any]]:
    """Current run of ``not_decided`` rounds, or None when healthy.

    An unreadable table is ``{"error": ...}`` — never reported as healthy.

    Tracked per coin, so one coin failing for hours is not hidden by the
    others deciding. Read-only; never changes what a model does.
    """
    try:
        rows = con.execute(
            "SELECT ts_ms, symbol, decision, cause, detail_json FROM lf_decisions"
            " WHERE model=? AND dry=0 AND ts_ms BETWEEN ? AND ?"
            " ORDER BY ts_ms DESC, id DESC",
            (model, now_ms - _LF_FAIL_LOOKBACK_MS, now_ms)).fetchall()
    except sqlite3.Error as exc:
        logger.warning("%s decision health unreadable: %s", model, exc)
        return {"error": "decisões ilegíveis"}
    recovered: set = set()
    streaks: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        coin = str(r["symbol"])
        if coin in recovered:
            continue
        if r["decision"] != "not_decided":
            recovered.add(coin)
            continue
        sk = streaks.get(coin)
        if sk is None:
            cause = str(r["cause"] or "")
            try:
                detail = json.loads(r["detail_json"] or "{}")
                if isinstance(detail, dict) and detail.get("agent_cause"):
                    cause = str(detail["agent_cause"])
            except (json.JSONDecodeError, TypeError):
                pass
            sk = streaks[coin] = {"rounds": set(), "since_ms": 0, "cause": cause}
        sk["rounds"].add(int(r["ts_ms"]))
        sk["since_ms"] = int(r["ts_ms"])
    failing = {c: sk for c, sk in streaks.items()
               if len(sk["rounds"]) >= _LF_FAIL_MIN_ROUNDS
               and now_ms - sk["since_ms"] >= _LF_FAIL_MIN_MS}
    if not failing:
        return None
    worst = max(failing.values(), key=lambda sk: len(sk["rounds"]))
    return {
        "coins": sorted(failing),
        "rounds": len(worst["rounds"]),
        "since_ms": min(sk["since_ms"] for sk in failing.values()),
        "cause": worst["cause"] or None,
    }


def _lf_costs(trades: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Net PnL of the closed trades split into market move and costs.

    ``before_costs - slippage - fees + funding == net``. Slippage is recovered
    from the ledger's own fill rule (paper.py entry/exit_fill_price).
    """
    if not trades:
        return None
    from src.research.liquidatefun.models import SLIPPAGE_PCT
    slip = SLIPPAGE_PCT / 100.0
    fees = slippage = funding_paid = net = 0.0
    for t in trades:
        qty = float(t["qty"])
        exit_price = float(t["exit_price"])
        exit_mid = exit_price / ((1.0 - slip) if t["side"] == "long" else (1.0 + slip))
        slippage += qty * (abs(float(t["entry_price"]) - float(t["entry_mid"]))
                           + abs(exit_price - exit_mid))
        fees += float(t["entry_fee_usd"]) + float(t["exit_fee_usd"])
        funding_paid += float(t["funding_usd"] or 0.0)  # ledger: positive = paid
        net += float(t["pnl_net_usd"])
    return {
        "before_costs_usd": round(net + fees + slippage + funding_paid, 6),
        "slippage_usd": round(slippage, 6),
        "fees_usd": round(fees, 6),
        "funding_usd": round(-funding_paid, 6),  # display: positive = received
        "net_usd": round(net, 6),
        "costs_usd": round(fees + slippage, 6),
        "costs_per_trade_usd": round((fees + slippage) / len(trades), 6),
    }


# Minutes between decision rounds. Every running model writes a row per coin
# on each round, also when it does not enter. M5 follows its active spec.
_LF_DECISION_CADENCE_MIN = {"M1": 5, "M2": 5, "M3": 60, "M4": 15, "M6": 5}


def _lf_decision_gap(con: sqlite3.Connection, model: str, now_ms: int,
                     cadence_min: Optional[int],
                     running_since_ms: Optional[int]) -> Optional[Dict[str, Any]]:
    """Missing decision rounds, or None while the model keeps its rhythm.

    NAV and position writes do not count: M6's minute vigil keeps marking the
    book after its decision loop dies. For M6 only ``regular`` decisions
    count — events are irregular and may outlive the periodic loop. A round
    that ran and failed is ``_lf_failing_streak``'s business.
    """
    if not cadence_min:
        return None
    try:
        if model == "M6":
            m6_path = _LF_DIR / "m6" / "m6.db"
            m6_con = _ro(m6_path)
            if m6_con is None:
                return {"error": "m6.db ilegível"} if m6_path.exists() else None
            try:
                row = m6_con.execute(
                    "SELECT MAX(ts_ms) FROM lf_m6_decisions"
                    " WHERE kind='regular' AND ts_ms<=?", (now_ms,)).fetchone()
            finally:
                m6_con.close()
        else:
            row = con.execute(
                "SELECT MAX(ts_ms) FROM lf_decisions"
                " WHERE model=? AND dry=0 AND ts_ms<=?", (model, now_ms)).fetchone()
    except sqlite3.Error as exc:
        logger.warning("%s decision rhythm unreadable: %s", model, exc)
        return {"error": "decisões ilegíveis"}
    # a model that just started has no rounds yet: count from its start
    since = max(int(row[0] or 0), int(running_since_ms or 0))
    # more than two missed rounds, never under 30 minutes
    tolerance_ms = max(_LF_FAIL_MIN_MS, int(2.5 * cadence_min * 60_000))
    if not since or now_ms - since <= tolerance_ms:
        return None
    return {"since_ms": since, "cadence_min": int(cadence_min)}


def _lf_group_stats(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Closed-trade stats of one diagnostic group; honest nulls when empty."""
    out: Dict[str, Any] = {
        "n": len(trades), "wr": _wr([float(t["pnl_net_usd"]) for t in trades]),
        "pf": _lf_pf_rows(trades), "before_costs_usd": None, "costs_usd": None,
        "funding_usd": None, "net_usd": None, "net_per_trade_usd": None}
    costs = _lf_costs(trades)
    if costs:
        out.update({k: costs[k] for k in ("before_costs_usd", "costs_usd",
                                      "funding_usd", "net_usd")})
        out["net_per_trade_usd"] = round(costs["net_usd"] / len(trades), 6)
    return out


def _lf_m6_by_origin(trades: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """M6 closed trades split by the decision that opened them.

    Joined on the ``position_id`` in the opening decision's own
    ``execution_json`` — never on time. No match, unusable JSON or a position
    claimed by two kinds lands in ``unknown``. Diagnostic only: the split was
    chosen after seeing the data.
    """
    m6_path = _LF_DIR / "m6" / "m6.db"
    m6_con = _ro(m6_path)
    if m6_con is None:
        # no file is only normal before the first trade
        return {"error": "m6.db indisponível"} if trades or m6_path.exists() else None
    kinds: Dict[int, str] = {}
    try:
        rows = m6_con.execute(
            "SELECT kind, execution_json FROM lf_m6_decisions"
            " WHERE execution_json LIKE '%position_id%'").fetchall()
    except sqlite3.Error as exc:
        logger.warning("m6 origin split unreadable: %s", exc)
        return {"error": "origem ilegível"}
    finally:
        m6_con.close()
    for r in rows:
        try:
            execution = json.loads(r["execution_json"])
        except (json.JSONDecodeError, TypeError):
            continue
        for ex in execution.values() if isinstance(execution, dict) else ():
            if not isinstance(ex, dict) or ex.get("status") != "opened":
                continue
            try:
                position_id = int(ex["position_id"])
            except (KeyError, TypeError, ValueError):
                continue
            kind = str(r["kind"])
            kinds[position_id] = (kind if kinds.get(position_id, kind) == kind
                                  else "unknown")
    groups: Dict[str, List[Dict[str, Any]]] = {"regular": [], "event": [], "unknown": []}
    for t in trades:
        kind = kinds.get(int(t["position_id"]), "unknown")
        groups[kind if kind in groups else "unknown"].append(t)
    return {k: _lf_group_stats(ts) for k, ts in groups.items()}


# |signal| / θ at entry. Edges fixed on 2026-12-27 before looking at any
# result by intensity — do not tune them to the outcomes.
_LF_M1_INTENSITY = (("1x_1.5x", 1.0, 1.5), ("1.5x_2x", 1.5, 2.0),
                    ("2x_plus", 2.0, float("inf")))


def _lf_m1_by_intensity(con: sqlite3.Connection,
                        trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """M1 closed trades by order-imbalance strength at the entry decision.

    Uses the signal and θ recorded in the opening ``lf_decisions`` row (same
    instant, coin and side). Anything else goes to ``unknown``.
    """
    ratio: Dict[Tuple[int, str, str], Optional[float]] = {}
    try:
        for r in con.execute(
                "SELECT ts_ms, symbol, decision, signal, theta FROM lf_decisions"
                " WHERE model='M1' AND dry=0 AND cause IS NULL"
                " AND decision IN ('long','short')").fetchall():
            key = (int(r["ts_ms"]), str(r["symbol"]), str(r["decision"]))
            usable = key not in ratio and r["signal"] is not None and r["theta"]
            ratio[key] = abs(float(r["signal"])) / float(r["theta"]) if usable else None
    except sqlite3.Error as exc:
        logger.warning("m1 intensity unreadable: %s", exc)
        return {"error": "intensidade ilegível"}
    groups: Dict[str, List[Dict[str, Any]]] = {b[0]: [] for b in _LF_M1_INTENSITY}
    groups["unknown"] = []
    for t in trades:
        x = ratio.get((int(t["entry_ts_ms"]), str(t["symbol"]), str(t["side"])))
        name = next((b[0] for b in _LF_M1_INTENSITY
                     if x is not None and b[1] <= x < b[2]), "unknown")
        groups[name].append(t)
    return {k: {"all": _lf_group_stats(ts),
                "long": _lf_group_stats([t for t in ts if t["side"] == "long"]),
                "short": _lf_group_stats([t for t in ts if t["side"] == "short"])}
            for k, ts in groups.items()}


def _lf_m4_direction(con: sqlite3.Connection, trades: List[Dict[str, Any]],
                     positions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """M4 long/short balance: what it decided and how each side did."""
    counts = {k: 0 for k in ("long", "short", "hold", "no_entry", "not_decided")}
    try:
        for r in con.execute(
                "SELECT decision, COUNT(*) n FROM lf_decisions"
                " WHERE model='M4' AND dry=0 GROUP BY decision").fetchall():
            counts[str(r["decision"])] = int(r["n"])
    except sqlite3.Error as exc:
        logger.warning("m4 direction unreadable: %s", exc)
        return {"error": "decisões ilegíveis"}
    total = sum(counts.values())
    out: Dict[str, Any] = {
        "decisions": {k: {"n": n, "pct": round(100.0 * n / total, 1) if total else None}
                      for k, n in counts.items()},
        "sides": {}}
    for side in ("long", "short"):
        ts = [t for t in trades if t["side"] == side]
        n_open = sum(1 for p in positions if p["side"] == side)
        out["sides"][side] = {
            **_lf_group_stats(ts), "n_open": n_open, "n_opened": len(ts) + n_open,
            "by_symbol": {c: _lf_group_stats([t for t in ts if t["symbol"] == c])
                          for c in sorted({str(t["symbol"]) for t in ts})}}
    return out


def _lf_model_row(con: sqlite3.Connection, model: str, now_ms: int,
                  thetas: Optional[Dict[str, Dict[str, float]]],
                  dry_gate: bool, marks: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    from src.research.liquidatefun.models import (
        CAPITAL_PER_MODEL_USD, FRESHNESS_MID_MS, KILL_DD_FRAC, KILL_N_INDEP,
        M3_THRESHOLD_PCT,
    )
    # MIN_N_INDEP_CONCLUSIVE lives in paper.py (not models.py); import here to
    # keep the frozen numbers single-sourced without making this module write.
    from src.research.liquidatefun.paper import MATURITY_MS, MIN_N_INDEP_CONCLUSIVE

    try:
        st_row = con.execute(
            "SELECT * FROM lf_model_state WHERE model=?", (model,)).fetchone()
    except sqlite3.Error:
        st_row = None
    st = dict(st_row) if st_row else {
        "model": model, "state": "running", "cause": "sem estado gravado",
        "since_ms": None, "nav_peak": CAPITAL_PER_MODEL_USD,
        "first_trade_ts_ms": None, "verdict": None,
    }

    try:
        trades = [dict(r) for r in con.execute(
            "SELECT * FROM lf_trades WHERE model=? AND dry=0"
            " ORDER BY entry_ts_ms", (model,)).fetchall()]
    except sqlite3.Error:
        trades = []
    try:
        pos_rows = [dict(r) for r in con.execute(
            "SELECT * FROM lf_positions WHERE model=? AND status='open'"
            " ORDER BY id", (model,)).fetchall()]
    except sqlite3.Error:
        pos_rows = []
    try:
        nav_rows = [dict(r) for r in con.execute(
            "SELECT ts_ms, nav FROM lf_nav WHERE model=? ORDER BY ts_ms",
            (model,)).fetchall()]
    except sqlite3.Error:
        nav_rows = []
    # PnL today (UTC) — read-only diff of the nav series: latest nav minus
    # the last nav at-or-before UTC midnight. Without a midnight baseline
    # the value is honestly null — zero would fabricate a flat day.
    pnl_today: Optional[float] = None
    if nav_rows:
        utc_midnight_ms = (now_ms // _MS_DAY) * _MS_DAY
        baseline = None
        latest = None
        for nr in nav_rows:
            latest = float(nr["nav"])
            if int(nr["ts_ms"]) <= utc_midnight_ms:
                baseline = float(nr["nav"])
        if baseline is not None and latest is not None:
            pnl_today = round(latest - baseline, 6)
    if pnl_today is None and not trades and not pos_rows:
        # never traded and flat: nav is definitionally $10k at midnight and
        # now, so the day PnL is exactly zero — not unknown. A model with
        # trades (or an open position) and no baseline stays honestly null
        # and keeps the summary «partial» (owner audit 2026-12-23 item 9).
        pnl_today = 0.0
    try:
        dec_rows = con.execute(
            "SELECT decision, dry, cause FROM lf_decisions"
            " WHERE model=? AND ts_ms >= ?", (model, now_ms - _MS_DAY)).fetchall()
    except sqlite3.Error:
        dec_rows = []

    positions: List[Dict[str, Any]] = []
    for p in pos_rows:
        mark_info = marks.get(str(p["symbol"]))
        mark = mark_info.get("mid") if mark_info else None
        mark_ts = mark_info.get("ts_ms") if mark_info else None
        mark_age_ms = now_ms - int(mark_ts) if mark_ts is not None else None
        mark_fresh = (mark is not None and mark_age_ms is not None
                      and mark_age_ms <= _LF_DISPLAY_MARK_STALE_MS)
        unreal = None
        if mark is not None and mark_fresh:
            unreal = round(_lf_gross_unreal(
                str(p["side"]), float(p["qty"]), float(p["entry_price"]),
                float(mark)), 4)
        positions.append({
            "symbol": p["symbol"], "side": p["side"],
            "qty": round(float(p["qty"]), 8),
            "entry": round(float(p["entry_price"]), 8),
            "entry_ms": int(p["entry_ts_ms"]),
            "mark": mark, "mark_ts_ms": mark_ts,
            "mark_age_ms": mark_age_ms, "mark_fresh": mark_fresh,
            "unreal_usd": unreal,
            # ledger sign: positive = cost paid. Display convention is
            # income-positive, so invert at the read layer.
            "funding_usd": round(-float(p.get("funding_usd") or 0.0), 6),
        })
    marked_unreal = [p["unreal_usd"] for p in positions if p["unreal_usd"] is not None]
    open_unreal = (round(sum(marked_unreal), 4)
                   if positions and len(marked_unreal) == len(positions) else None)

    realized = round(sum(float(t["pnl_net_usd"]) for t in trades), 6)
    equity = [(int(r["ts_ms"]), round(float(r["nav"]), 6)) for r in nav_rows]
    if equity:
        nav = equity[-1][1]
    else:
        nav = CAPITAL_PER_MODEL_USD + realized + (open_unreal or 0.0)
        cum = CAPITAL_PER_MODEL_USD
        for t in trades:
            cum += float(t["pnl_net_usd"])
            equity.append((int(t["exit_ts_ms"]), round(cum, 6)))
    equity = _downsample(equity)
    net = round(nav - CAPITAL_PER_MODEL_USD, 6)

    n_indep = _lf_n_indep_rows(trades)
    wr = _wr([float(t["pnl_net_usd"]) for t in trades])
    pf = _lf_pf_rows(trades)
    data_gap_flagged = [t for t in trades if int(t.get("data_gap") or 0) == 1]
    diagnostics = {
        "data_gap": {
            "trades_with_data_gap": len(data_gap_flagged),
            "total_trades": len(trades),
            "max_gap_min": max((int(t.get("data_gap_min") or 0) for t in trades),
                               default=0),
        },
        "clusters": _lf_overlap_clusters(trades),
    }

    if model == "M1":
        theta_map = {c: (thetas or {}).get("theta1", {}).get(c)
                     for c in _LF_COIN_ORDER}
        theta_unit = "frac"
    elif model == "M2":
        theta_map = {c: (thetas or {}).get("theta2", {}).get(c)
                     for c in _LF_COIN_ORDER}
        theta_unit = "frac"
    elif model == "M3":
        theta_map = {c: M3_THRESHOLD_PCT for c in _LF_COIN_ORDER}
        theta_unit = "pp_8h"
    else:
        theta_map = {c: None for c in _LF_COIN_ORDER}
        theta_unit = "llm"
    missing_theta = [c for c, v in theta_map.items() if v is None]
    awaiting = model in ("M1", "M2") and len(missing_theta) == len(_LF_COIN_ORDER)

    last_write = _lf_latest_write_ms(con, model)
    peak = float(st.get("nav_peak") or CAPITAL_PER_MODEL_USD)
    if equity:
        peak = max(peak, max(v for _t, v in equity))
    dd_frac = max(0.0, (peak - nav) / CAPITAL_PER_MODEL_USD)
    dd_pct = round(-100.0 * dd_frac, 3)
    first = st.get("first_trade_ts_ms")
    clock_days = (round(max(0.0, (now_ms - int(first)) / _MS_DAY), 1)
                  if first else None)
    window = _lf_experiment_window()
    readout_ms = (window["window_end_ms"] if window["window_end_ms"] is not None
                  else (int(first) + MATURITY_MS if first else None))

    apy = None
    if len(equity) >= 2 and equity[-1][0] > equity[0][0] and nav > 0:
        span = equity[-1][0] - equity[0][0]
        apy = round(((nav / CAPITAL_PER_MODEL_USD) ** (_MS_YEAR / span) - 1.0)
                    * 100.0, 2)

    raw_state = str(st.get("state") or "running")
    verdict = str(st.get("verdict") or "").upper() or None
    cause = str(st.get("cause") or "")
    terminal = verdict in ("KILL", "INCONCLUSIVO", "SEM_KILL") or raw_state in (
        "closed", "inconclusive")
    if verdict == "INCONCLUSIVO" or raw_state == "inconclusive":
        state = "inconclusive"
        state_detail = "INCONCLUSIVO" + (f" · {cause}" if cause else "")
    elif verdict == "SEM_KILL":
        state = "sem_kill"
        state_detail = "SEM_KILL — evidência para screening posterior"
    elif verdict == "KILL" or raw_state == "closed":
        state = "closed"
        state_detail = "KILL" + (f" · {cause}" if cause else "")
        terminal = True
    elif last_write is None:
        state = "stale"
        state_detail = "daemon sem escritas"
    elif now_ms - last_write > _LF_STALE_MS:
        state = "stale"
        state_detail = f"daemon stale há {int((now_ms - last_write) / 60_000)}m"
    elif raw_state == "closing":
        state = "closing"
        state_detail = "a fechar posições" + (f" · {cause}" if cause else "")
    elif raw_state == "dry":
        state = "dry"
        state_detail = "dry — decisões gravadas, sem trades"
    elif dry_gate:
        state = "dry"
        state_detail = "dry — à espera de experiment_start.json; decisões gravadas, sem trades"
    elif awaiting:
        state = "awaiting_calibration"
        state_detail = "θ por calibrar — sem entradas"
    elif raw_state == "maturing":
        state = "maturing"
        state_detail = "maturação 90d — sem novas entradas"
    else:
        state = "running"
        state_detail = "em posição" if positions else "a correr"

    card: Dict[str, Any] = {
        "id": f"lf_{model.lower()}", "model": model, "name": f"LF-{model}",
        "kind": "experiment",
        "state": state, "state_detail": state_detail,
        "terminal": terminal,
        "verdict": verdict,
        "badge": ["badge-yellow", "EXPERIMENT — sem evidência"],
        "prereg_state": "EXPERIMENT — sem evidência · paper-only",
        "nav": round(nav, 6), "net": net, "net_unit": "usd",
        "pnl_today_usd": pnl_today,
        "apy": apy, "wr": wr, "pf": pf,
        "n": n_indep, "n_indep": n_indep,
        "n_readout": KILL_N_INDEP, "kill_n": KILL_N_INDEP,
        "min_n": MIN_N_INDEP_CONCLUSIVE,
        "readout_ms": readout_ms,
        "dd_pct": dd_pct, "dd_limit_pct": -100.0 * KILL_DD_FRAC,
        "clock_days": clock_days,
        "clock_total_days": (window["window_total_days"]
                             if window["window_total_days"] is not None else None),
        "clock_started": first is not None,
        "window_label": window["window_label"],
        "window_start_ms": window["window_start_ms"],
        "window_end_ms": window["window_end_ms"],
        "benchmark": _lf_latest_benchmark(con, model),
        "n_open": len(positions), "open_unreal_usd": open_unreal,
        "n_closed": len(trades),
        "desc": _LF_MODEL_DESC.get(model, ""),
        "positions": positions,
        "equity": equity,
        "thetas": theta_map, "theta_unit": theta_unit,
        "theta_missing": missing_theta,
        "awaiting_calibration": awaiting,
        "decisions_24h": _lf_decisions_24h(dec_rows),
        "diagnostics": diagnostics,
        "failing": None if terminal else _lf_failing_streak(con, model, now_ms),
        "costs": _lf_costs(trades),
        "last_write_ms": last_write,
    }
    if model == "M4":
        agent = _lf_agent_stats(con, now_ms)
        versions = sorted({str(t.get("agent_version") or "sem versão")
                           for t in trades})
        agent["trade_versions"] = versions
        agent["direction"] = _lf_m4_direction(con, trades, positions)
        card["agent"] = agent
    if model == "M5":
        versions = sorted({str(t.get("agent_version") or "sem versão")[:12]
                           for t in trades})
        m5 = _lf_m5_stats(now_ms)
        m5["trade_versions"] = versions
        card["m5"] = m5
    if model == "M6":
        versions = sorted({str(t.get("agent_version") or "sem versão")[:12]
                           for t in trades})
        m6 = _lf_m6_stats(now_ms)
        m6["trade_versions"] = versions
        m6["by_origin"] = _lf_m6_by_origin(trades)
        card["m6"] = m6
    if model == "M1":
        card["by_intensity"] = _lf_m1_by_intensity(con, trades)
    # only while rounds are due: not stale (already flagged), dry, awaiting θ,
    # maturing/closing, or past the end of the window
    window_over = window["window_end_ms"] is not None and now_ms >= window["window_end_ms"]
    due = (state == "running" and raw_state == "running" and not window_over
           and not (model == "M6" and card["m6"].get("dry") is not False))
    cadence = (((card["m5"].get("spec") or {}).get("cadence_minutes"))
               if model == "M5" else _LF_DECISION_CADENCE_MIN.get(model))
    card["decision_gap"] = (_lf_decision_gap(con, model, now_ms, cadence,
                                             st.get("since_ms")) if due else None)
    # M5/M6 cannot decide without their own database, and NAV keeps moving
    # without it. A model that just started may not have created it yet.
    own = card.get("m5") or card.get("m6")
    if (due and own and not own["available"]
            and now_ms - int(st.get("since_ms") or 0) > _LF_FAIL_MIN_MS):
        card["decision_gap"] = {"error": f"{model.lower()}.db indisponível"}
    _mark_apy_reliability(card)
    return card


def _lf_m6_stats(now_ms: int) -> Dict[str, Any]:
    """Read-only M6 agent card fragment (Emenda 5): latest decision with
    per-coin action/reason/watching_for, today's detector events with their
    gate outcomes, Marin cost today/total against the 0.50 USD/day cap and
    the benchmark verdict when written. m6.db missing or partial degrades
    per fragment — never raises into the dashboard."""
    try:
        from src.research.liquidatefun.m6.store import DAILY_COST_CAP_USD as cost_cap  # noqa: PLC0415 — lazy import keeps the panel independent of m6 import health
    except Exception:  # noqa: BLE001 — the fragment never raises into the dashboard
        cost_cap = 0.50
    out: Dict[str, Any] = {
        "available": False,
        "latest_decision": None,
        "events_today": {"count": 0, "n_called": 0, "n_suppressed": 0,
                         "n_triggered": 0, "n_expired": 0, "items": []},
        "cost_today_usd": 0.0, "cost_total_usd": 0.0,
        "cost_cap_usd": cost_cap,
        "benchmark": None, "dry": None,
    }
    m6_path = _LF_DIR / "m6" / "m6.db"
    con = _ro(m6_path)
    if con is not None:
        try:
            row = con.execute(
                "SELECT * FROM lf_m6_decisions ORDER BY id DESC LIMIT 1").fetchone()
            if row is not None:
                actions: Dict[str, Any] = {}
                try:
                    actions = json.loads(row["final_actions_json"] or "{}")
                except Exception:
                    pass
                out["latest_decision"] = {
                    "ts_ms": int(row["ts_ms"]),
                    "kind": row["kind"],
                    "decision_status": row["decision_status"],
                    "cause": row["cause"],
                    "cost_usd": row["cost_usd"],
                    "data_ts_ms": row["data_ts_ms"],
                    "actions": actions,
                }
            day = datetime.fromtimestamp(now_ms / 1000, timezone.utc).strftime("%Y-%m-%d")
            day_start_ms = int(datetime.fromisoformat(day).replace(
                tzinfo=timezone.utc).timestamp() * 1000)
            items: List[Dict[str, Any]] = []
            counts = {"count": 0, "n_called": 0, "n_suppressed": 0,
                      "n_triggered": 0, "n_expired": 0}
            try:
                # the day's counts come from an unlimited aggregate — the
                # LIMIT below caps only the rows fetched for display
                agg = con.execute(
                    "SELECT status, COUNT(*) n FROM lf_m6_events WHERE ts_ms>=?"
                    " GROUP BY status", (day_start_ms,)).fetchall()
                for arow in agg:
                    status = str(arow[0] or "")
                    n = int(arow[1] or 0)
                    counts["count"] += n
                    key = f"n_{status}"
                    if key in counts:
                        counts[key] += n
                evrows = con.execute(
                    "SELECT * FROM lf_m6_events WHERE ts_ms>=? ORDER BY ts_ms DESC"
                    " LIMIT 40", (day_start_ms,)).fetchall()
                for ev in evrows:
                    items.append({
                        "ts_ms": int(ev["ts_ms"]), "coin": ev["coin"],
                        "detector": ev["cause"], "status": str(ev["status"] or ""),
                        "cause": ev["status_detail"],
                        "decision_id": ev["decision_id"],
                    })
            except sqlite3.Error:
                pass
            counts["items"] = items
            out["events_today"] = counts
            try:
                c = con.execute(
                    "SELECT COALESCE(SUM(cost_usd),0) FROM lf_m6_decisions"
                    " WHERE day=?", (day,)).fetchone()
                out["cost_today_usd"] = round(float(c[0] or 0.0), 8)
            except sqlite3.Error:
                pass
            try:
                c = con.execute(
                    "SELECT COALESCE(SUM(cost_usd),0) FROM lf_m6_decisions").fetchone()
                out["cost_total_usd"] = round(float(c[0] or 0.0), 8)
            except sqlite3.Error:
                pass
            try:
                meta = con.execute(
                    "SELECT value FROM lf_m6_meta WHERE key='final_benchmark'").fetchone()
                if meta:
                    bench = json.loads(meta["value"])
                    out["benchmark"] = _json_safe_nonfinite({
                        "verdict": bench.get("verdict"),
                        "cause": bench.get("cause"),
                        "real_pf": bench.get("real_pf"),
                        "p99": bench.get("p99"),
                        "p95": bench.get("p95"),
                        "percentile_of_real": bench.get("percentile_of_real"),
                        "n_replicas": bench.get("n_replicas"),
                        "n_indep": bench.get("n_indep"),
                        "b1": bench.get("b1"),
                        "b2": bench.get("b2"),
                    })
            except (sqlite3.Error, json.JSONDecodeError):
                pass
            out["available"] = True
        except sqlite3.Error as exc:
            logger.warning("m6 stats degraded: %s", type(exc).__name__)
        finally:
            con.close()
    # dry state — m6_start.json is the owner gate, independent of the DB
    try:
        from src.research.liquidatefun.m6.engine import m6_started  # noqa: PLC0415
        out["dry"] = not m6_started(_LF_DIR / "m6_start.json", now_ms)
    except Exception:  # noqa: BLE001
        out["dry"] = None
    return out


def _lf_m5_spec_readable(spec: Dict[str, Any], sha: str,
                         effective_ts_ms: Optional[int]) -> Dict[str, Any]:
    """Human-readable rendering of the declarative spec — the card shows
    exactly what trades, in the owner's language, never raw JSON only."""
    def _side(block: Optional[Dict[str, Any]]) -> Optional[List[str]]:
        if not block:
            return None
        logic = block.get("logic", "all")
        conds = [f"{c['feature']} {c['op']} {c['value']}"
                 for c in block.get("conditions", [])]
        return [f"({' E '.join(conds)})" if logic == "all" else f"({' OU '.join(conds)})"]
    exits = spec.get("exit") or {}
    return {
        "name": spec.get("name"), "sha_short": sha[:12],
        "effective_ts_ms": effective_ts_ms,
        "coins": spec.get("coins"), "cadence_minutes": spec.get("cadence_minutes"),
        "sl_pct": exits.get("sl_pct"), "tp_pct": exits.get("tp_pct"),
        "hold_hours": exits.get("hold_hours"),
        "long": _side((spec.get("entries") or {}).get("long")),
        "short": _side((spec.get("entries") or {}).get("short")),
    }


def _lf_m5_stats(now_ms: int) -> Dict[str, Any]:
    """Read-only M5 agent card fragment: active spec readable, change
    timeline with clickable sources, current research session, Marin
    cost/day, LF quota use, benchmark verdict. m5.db missing or partial
    degrades per fragment — never raises into the dashboard."""
    try:
        from src.research.liquidatefun.m5.research import DAILY_COST_CAP_USD as cost_cap  # noqa: PLC0415 — lazy import keeps the panel independent of m5 import health
    except Exception:  # noqa: BLE001 — the fragment never raises into the dashboard
        cost_cap = 0.5  # owner decision 2026-12-22 — last-resort fallback
    out: Dict[str, Any] = {
        "available": False,
        "spec": None, "pending": None, "changes": [],
        "session": None, "cost_today_usd": 0.0, "cost_total_usd": 0.0,
        "cost_cap_usd": cost_cap,
        "lf_quota": None, "benchmark": None, "n_specs": 0,
    }
    m5_path = _LF_DIR / "m5" / "m5.db"
    con = _ro(m5_path)
    if con is not None:
        try:
            active = con.execute(
                "SELECT * FROM lf_m5_specs WHERE status='active'"
                " ORDER BY effective_ts_ms DESC LIMIT 1").fetchone()
            if active:
                try:
                    spec = json.loads(active["spec_json"])
                    out["spec"] = _lf_m5_spec_readable(
                        spec, active["sha256"], active["effective_ts_ms"])
                except Exception:
                    pass
            pending = con.execute(
                "SELECT * FROM lf_m5_specs WHERE status='pending'"
                " ORDER BY proposed_ts_ms DESC LIMIT 1").fetchone()
            if pending:
                try:
                    pspec = json.loads(pending["spec_json"])
                    out["pending"] = _lf_m5_spec_readable(
                        pspec, pending["sha256"], None)
                except Exception:
                    pass
            try:
                out["n_specs"] = int(con.execute(
                    "SELECT COUNT(*) FROM lf_m5_specs WHERE status IN"
                    " ('active','superseded','pending')").fetchone()[0])
            except sqlite3.Error:
                pass
            changes: List[Dict[str, Any]] = []
            for row in con.execute(
                    "SELECT * FROM lf_agent_changes ORDER BY ts_ms DESC LIMIT 20").fetchall():
                sources: List[str] = []
                try:
                    sources = list(json.loads(row["sources_json"] or "[]"))
                except Exception:
                    pass
                bt: Dict[str, Any] = {}
                try:
                    bt = json.loads(row["backtest_json"] or "{}")
                except Exception:
                    pass
                metrics = bt.get("metrics") or {}
                changes.append({
                    "ts_ms": int(row["ts_ms"]),
                    "spec_name": row["spec_name"],
                    "new_sha_short": str(row["new_sha256"] or "")[:12],
                    "old_sha_short": str(row["old_sha256"] or "")[:12] or None,
                    "justification": row["justification"],
                    "sources": sources,
                    "pnl_usd_at_change": row["pnl_usd_at_change"],
                    "nav_at_change": row["nav_at_change"],
                    "backtest_pf": metrics.get("pf_net"),
                    "backtest_n_trades": metrics.get("n_trades"),
                })
            out["changes"] = changes
            # latest session + tool usage
            sess = con.execute(
                "SELECT * FROM lf_m5_sessions ORDER BY start_ts_ms DESC LIMIT 1").fetchone()
            if sess:
                tools_used: Dict[str, int] = {}
                try:
                    for trow in con.execute(
                            "SELECT tool_name, COUNT(*) n FROM lf_m5_steps"
                            " WHERE session_uuid=? AND tool_name IS NOT NULL"
                            " GROUP BY tool_name", (sess["session_uuid"],)).fetchall():
                        tools_used[str(trow["tool_name"])] = int(trow["n"])
                except sqlite3.Error:
                    pass
                out["session"] = {
                    "kind": sess["kind"], "status": sess["status"],
                    "outcome": sess["outcome"],
                    "start_ts_ms": int(sess["start_ts_ms"]),
                    "end_ts_ms": sess["end_ts_ms"],
                    "steps": int(sess["steps"] or 0),
                    "cost_usd": round(float(sess["cost_usd"] or 0.0), 8),
                    "tokens_in": int(sess["tokens_in"] or 0),
                    "tokens_out": int(sess["tokens_out"] or 0),
                    "tools_used": tools_used,
                    "cause": sess["cause"],
                }
            day = datetime.fromtimestamp(now_ms / 1000, timezone.utc).strftime("%Y-%m-%d")
            try:
                row = con.execute(
                    "SELECT COALESCE(SUM(cost_usd),0) c FROM lf_m5_steps"
                    " WHERE cost_usd IS NOT NULL"
                    " AND date(ts_ms/1000, 'unixepoch') = ?", (day,)).fetchone()
                out["cost_today_usd"] = round(float(row["c"] or 0.0), 8)
            except sqlite3.Error:
                pass
            try:
                row = con.execute(
                    "SELECT COALESCE(SUM(cost_usd),0) c FROM lf_m5_steps"
                    " WHERE cost_usd IS NOT NULL").fetchone()
                out["cost_total_usd"] = round(float(row["c"] or 0.0), 8)
            except sqlite3.Error:
                pass
            try:
                meta = con.execute(
                    "SELECT value FROM lf_m5_meta WHERE key='final_benchmark'").fetchone()
                if meta:
                    bench = json.loads(meta["value"])
                    out["benchmark"] = _json_safe_nonfinite({
                        "verdict": bench.get("verdict"),
                        "cause": bench.get("cause"),
                        "real_pf": bench.get("real_pf"),
                        "p99": bench.get("p99"),
                        "p95": bench.get("p95"),
                        "percentile_of_real": bench.get("percentile_of_real"),
                        "n_replicas": bench.get("n_replicas"),
                        "n_indep": bench.get("n_indep"),
                        "b1": bench.get("b1"),
                        "b2": bench.get("b2"),
                    })
            except (sqlite3.Error, json.JSONDecodeError):
                pass
            out["available"] = True
        except sqlite3.Error as exc:
            logger.warning("m5 stats degraded: %s", type(exc).__name__)
        finally:
            con.close()
    # LF quota — the shared budget file, read-only best effort
    budget_path = _LF_DIR / "api_budget.json"
    try:
        raw = json.loads(budget_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and "by_consumer" in raw:
            out["lf_quota"] = {
                "date": raw.get("date"),
                "m5_used": int((raw.get("by_consumer") or {}).get("m5", 0)),
                "m5_cap": 150,
                "total_used": int(raw.get("total", 0)),
                "total_cap": 1000,
            }
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return out


def _lf_summary_fragment(rows: List[Dict[str, Any]], now_ms: int) -> Dict[str, Any]:
    """LF-experiment aggregate for the Principal summary strip.

    These six rows share one experiment, one accounting model and one
    window, so summing them is meaningful — this never mixes in the old
    engine or any other portfolio. ``pnl_today_partial`` flags honest
    incompleteness: some models lack a midnight nav baseline, so the sum
    covers only those that have one.
    """
    today_vals = [r["pnl_today_usd"] for r in rows if r.get("pnl_today_usd") is not None]
    n_missing = sum(1 for r in rows
                    if not r.get("terminal") and r.get("pnl_today_usd") is None)
    pnl_today = round(sum(today_vals), 6) if today_vals else None
    pnl_total = round(sum(float(r["net"]) for r in rows if r.get("net") is not None), 6)
    n_open = sum(int(r.get("n_open") or 0) for r in rows)
    window_day = None
    window_total = None
    w0 = next((r for r in rows
               if r.get("window_start_ms") is not None and r.get("window_end_ms") is not None),
              None)
    if w0 is not None:
        start = int(w0["window_start_ms"])
        end = int(w0["window_end_ms"])
        total_ms = end - start
        if total_ms > 0:
            window_total = int(round(total_ms / _MS_DAY))
            elapsed = max(0, min(now_ms - start, total_ms))
            window_day = int(elapsed // _MS_DAY) + 1
    return {
        "pnl_today_usd": pnl_today,
        "pnl_today_partial": n_missing > 0,
        "pnl_total_usd": pnl_total,
        "n_open": n_open,
        "window_day": window_day,
        "window_total_days": window_total,
    }


def _openpos_entry(entry_ms: Any, now: int) -> Tuple[Optional[int], Optional[int]]:
    try:
        ms = int(entry_ms or 0)
    except (TypeError, ValueError):
        ms = 0
    return (ms or None, max(0, now - ms) if ms else None)


def build_open_positions_payload(now_ms: Optional[int] = None,
                                 engine_positions: Optional[List[Dict[str, Any]]] = None,
                                 models_payload: Optional[Dict[str, Any]] = None
                                 ) -> Dict[str, Any]:
    """Unified open-positions table across every ledger, read-only.

    Rows are labeled per source — ``LF-<model>`` for the experiment, the
    engine position's own strategy name for the old motor, and one row per
    shadow-ledger position for CarryA1 / UnlockShort / Boros. ResMom is a
    single aggregated row for the registered arm (count in «N moedas») with
    the per-leg detail embedded in ``legs`` — reference arms labeled as
    such. Fields the ledger does not have are honest nulls (the UI renders
    «—»), never invented numbers.

    Every source is read independently: a missing or unreadable ledger
    names itself in ``errors`` — «sem posições abertas» is only honest when
    ``all_sources_read`` is true. The caller may pass a cached models
    payload to avoid recomputation.
    """
    now = now_ms or int(time.time() * 1000)
    rows: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []

    # ── Liquidate.Fun models ──
    try:
        models = models_payload or build_liquidatefun_models_payload(now)
        if models.get("state") == "error" or not models.get("rows"):
            detail = models.get("state_detail") or models.get("error") or "paper.db ausente"
            errors.append({"source": "Liquidate.Fun", "detail": str(detail)})
        for r in models.get("rows", []):
            model = r.get("model")
            for p in r.get("positions") or []:
                e_ms, age = _openpos_entry(p.get("entry_ms"), now)
                rows.append({
                    "source": f"LF-{model}",
                    "symbol": p.get("symbol"),
                    "side": p.get("side"),
                    "qty": p.get("qty"),
                    "entry": p.get("entry"),
                    "unreal_usd": p.get("unreal_usd"),
                    "mark_fresh": p.get("mark_fresh"),
                    "entry_ms": e_ms,
                    "age_ms": age,
                })
    except Exception as exc:  # noqa: BLE001 — other sources still render
        errors.append({"source": "Liquidate.Fun", "detail": str(exc)})

    # ── old engine (in-process positions passed by the caller) ──
    for p in engine_positions or []:
        e_ms, age = _openpos_entry(p.get("entry_time"), now)
        rows.append({
            "source": str(p.get("strategy") or "motor"),
            "symbol": p.get("symbol"),
            "side": p.get("side"),
            "qty": p.get("size"),
            "entry": p.get("entry_price"),
            "unreal_usd": p.get("unrealized_pnl"),
            "mark_fresh": True,
            "entry_ms": e_ms,
            "age_ms": age,
        })

    # ── shadow ledgers — each one probed so a missing/corrupt db names
    # itself instead of silently reading as flat ──
    def _probe(label: str, db_name: str, table: str,
               extract) -> None:
        db_path = _RESEARCH / db_name
        if not db_path.exists():
            errors.append({"source": label, "detail": "ledger ausente"})
            return
        try:
            probe = _ro(db_path, timeout=2.0)
            if probe is None:
                errors.append({"source": label, "detail": "ledger ilegível"})
                return
            try:
                has_table = probe.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table'"
                    " AND name=?", (table,)).fetchone()
                if not has_table:
                    errors.append({"source": label,
                                   "detail": f"tabela {table} em falta"})
                    return
            finally:
                probe.close()
            extract()
        except Exception as exc:  # noqa: BLE001 — one source never kills the rest
            errors.append({"source": label, "detail": str(exc)})

    def _carry() -> None:
        for o in _carry_detail(now)["open"]:
            e_ms, age = _openpos_entry(o.get("entry_ms"), now)
            rows.append({
                "source": "CarryA1",
                "symbol": o.get("symbol"),
                "side": o.get("side"),
                "qty": o.get("size"),
                "entry": o.get("entry"),
                "unreal_usd": o.get("unreal_usd"),
                "mark_fresh": True,
                "entry_ms": e_ms,
                "age_ms": age,
            })

    def _unlock() -> None:
        for o in _unlock_detail(now)["open"]:
            e_ms, age = _openpos_entry(o.get("entry_ms"), now)
            rows.append({
                "source": "UnlockShort",
                "symbol": o.get("symbol"),
                "side": o.get("side"),
                "qty": o.get("size"),
                "entry": o.get("entry"),
                # no mark-to-market in the ledger — honest null renders «—»
                "unreal_usd": o.get("unreal_usd"),
                "mark_fresh": True,
                "entry_ms": e_ms,
                "age_ms": age,
            })

    def _boros() -> None:
        for o in _boros_detail(now)["open"]:
            e_ms, age = _openpos_entry(o.get("entry_ms"), now)
            rows.append({
                "source": "Boros",
                "symbol": o.get("symbol"),
                "side": o.get("side"),
                "qty": o.get("size"),
                # entry terms are a fixed rate, not a price — «entrada»
                # stays honestly empty rather than dressed as a dollar price
                "entry": None,
                "unreal_usd": o.get("unreal_usd"),
                "mark_fresh": True,
                "entry_ms": e_ms,
                "age_ms": age,
            })

    def _resmom() -> None:
        d = _resmom_detail(now)
        legs: List[Dict[str, Any]] = []
        reg_ms: List[int] = []
        for o in d["open"]:
            arm = str(o.get("arm") or "?")
            e_ms, age = _openpos_entry(o.get("entry_ms"), now)
            legs.append({
                "arm": arm,
                "arm_label": _resmom_arm_label(arm),
                "symbol": o.get("symbol"),
                "side": o.get("side"),
                "qty": o.get("size"),
                "entry": o.get("entry"),
                "unreal_usd": o.get("unreal_usd"),
                "entry_ms": e_ms,
                "age_ms": age,
            })
            if arm == _RESMOM_REG_ARM and e_ms:
                reg_ms.append(e_ms)
        reg_legs = [l for l in legs if l["arm"] == _RESMOM_REG_ARM]
        if reg_legs:
            oldest = min(reg_ms) if reg_ms else None
            rows.append({
                "source": _resmom_arm_label(_RESMOM_REG_ARM),
                "symbol": f"{len(reg_legs)} moedas",
                "side": None,
                "qty": None,
                "entry": None,
                # no marks in the ledger — honest null renders «—»
                "unreal_usd": None,
                "mark_fresh": True,
                "entry_ms": oldest,
                "age_ms": max(0, now - oldest) if oldest else None,
                "aggregate": True,
                "legs": legs,
            })

    _probe("CarryA1", "carry_shadow.db", "episodes", _carry)
    _probe("UnlockShort", "unlock_shadow.db", "unlock_sims", _unlock)
    _probe("Boros", "boros_shadow.db", "boros_trades", _boros)
    _probe("ResMom", "resmom_shadow.db", "resmom_positions", _resmom)

    rows.sort(key=lambda r: r.get("entry_ms") or 0, reverse=True)
    return {
        "rows": rows,
        "errors": errors,
        "all_sources_read": not errors,
        "generated_ms": now,
    }


def build_liquidatefun_models_payload(now_ms: Optional[int] = None) -> Dict[str, Any]:
    """Phase 4/5 card payload for Liquidate.Fun paper models M1–M4.

    Missing paper.db is an explicit error with no fabricated rows/zeros. A
    present DB degrades per fragment and never raises into the dashboard.
    """
    now = now_ms or int(time.time() * 1000)
    payload: Dict[str, Any] = {
        "state": "error", "state_detail": "paper.db ausente",
        "generated_ms": now,
        "badge": "EXPERIMENT — sem evidência",
        "rows": [], "db_size_mb": None,
    }
    db_path = _LF_DIR / "paper.db"
    size_bytes = _lf_db_disk_bytes(db_path)
    if size_bytes is not None:
        payload["db_size_mb"] = round(size_bytes / 1e6, 2)
    con = _ro(db_path)
    if con is None:
        if db_path.exists():
            payload["state_detail"] = "paper.db ilegível ou bloqueada"
        return payload
    try:
        from src.research.liquidatefun.models import experiment_started, load_thetas
        thetas = load_thetas(_LF_DIR / "thetas.json")
        dry_gate = not experiment_started(_LF_DIR / "experiment_start.json")
        marks = _lf_latest_marks()
        rows = [_lf_model_row(con, model, now, thetas, dry_gate, marks)
                for model in _LF_MODEL_ORDER]
        payload["rows"] = rows
        payload["summary"] = _lf_summary_fragment(rows, now)
        active = [r for r in rows if not r.get("terminal")]
        if active and any(r["state"] != "stale" for r in active):
            payload["state"] = "running"
            payload["state_detail"] = "a ler paper.db"
        elif active:
            payload["state"] = "stale"
            payload["state_detail"] = "daemon stale"
        else:
            payload["state"] = "closed"
            payload["state_detail"] = "modelos terminais"
        return payload
    except Exception as exc:  # noqa: BLE001 — read-only dashboard must degrade
        logger.warning("liquidatefun_models build failed: %s", exc)
        payload["state_detail"] = f"erro a ler paper.db: {type(exc).__name__}"
        payload["rows"] = []
        return payload
    finally:
        con.close()


def _lf_detail_model(model: str, now_ms: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {"open": [], "closed": [], "equity": [], "dd": []}
    con = _ro(_LF_DIR / "paper.db")
    if con is None:
        return out
    try:
        from src.research.liquidatefun.models import (
            CAPITAL_PER_MODEL_USD, FRESHNESS_MID_MS)
        marks = _lf_latest_marks()
        for p in con.execute(
                "SELECT * FROM lf_positions WHERE model=? AND status='open'"
                " ORDER BY id", (model,)).fetchall():
            mark_info = marks.get(str(p["symbol"]))
            mark = mark_info.get("mid") if mark_info else None
            mark_ts = mark_info.get("ts_ms") if mark_info else None
            mark_fresh = (mark is not None and mark_ts is not None
                          and now_ms - int(mark_ts) <= _LF_DISPLAY_MARK_STALE_MS)
            unreal = None
            if mark is not None and mark_fresh:
                unreal = round(_lf_gross_unreal(
                    str(p["side"]), float(p["qty"]), float(p["entry_price"]),
                    float(mark)), 4)
            out["open"].append({
                "symbol": p["symbol"], "side": p["side"], "size": p["qty"],
                "entry": p["entry_price"], "mark": mark,
                "mark_fresh": mark_fresh,
                "unreal_usd": unreal, "entry_ms": p["entry_ts_ms"]})
        series: List[Tuple[int, float]] = []
        for r in con.execute(
                "SELECT ts_ms, nav FROM lf_nav WHERE model=? ORDER BY ts_ms",
                (model,)).fetchall():
            series.append((int(r["ts_ms"]), float(r["nav"])))
        out["equity"] = _downsample(series)
        peak = CAPITAL_PER_MODEL_USD
        dd: List[Tuple[int, float]] = []
        for ts, nav in series:
            peak = max(peak, nav)
            dd.append((ts, round(-100.0 * max(0.0, peak - nav)
                                 / CAPITAL_PER_MODEL_USD, 4)))
        out["dd"] = _downsample(dd)
        for t in con.execute(
                "SELECT * FROM lf_trades WHERE model=? AND dry=0"
                " ORDER BY exit_ts_ms DESC LIMIT 200", (model,)).fetchall():
            notional = float(t["notional_usd"] or 0.0)
            pnl = float(t["pnl_net_usd"])
            out["closed"].append({
                "symbol": t["symbol"], "side": t["side"], "size": t["qty"],
                "entry": t["entry_price"], "exit": t["exit_price"],
                "pnl_usd": round(pnl, 6),
                "pnl_pct": round(100.0 * pnl / notional, 4) if notional else None,
                # ledger positive = cost; display income-positive
                "funding_usd": round(-float(t["funding_usd"] or 0.0), 6),
                "fees_usd": round(float(t["entry_fee_usd"]) + float(t["exit_fee_usd"]), 6),
                "entry_ms": t["entry_ts_ms"], "exit_ms": t["exit_ts_ms"],
                "reason": t["exit_reason"]})
        return out
    except Exception:  # noqa: BLE001
        return out
    finally:
        con.close()


def _lf_detail_for_sid(sid: str, now_ms: int) -> Dict[str, Any]:
    model = sid[-2:].upper() if sid.lower().startswith("lf_m") else ""
    if model not in _LF_MODEL_ORDER:
        return {"open": [], "closed": [], "equity": [], "dd": []}
    return _lf_detail_model(model, now_ms)


for _lf_model in _LF_MODEL_ORDER:
    _sid = f"lf_{_lf_model.lower()}"
    _DETAILS[_sid] = (
        lambda model: lambda now: _lf_detail_model(model, now))(_lf_model)


# ── Liquidate.Fun · recolha — collection observability, zero trades ──────
#
# Phase 2 card (owner directive 2026-12-18): budget per consumer, per-endpoint
# freshness, failure/alert rates, DB MB/day, live S1/S2/S3 per coin with 24h
# series, calibration progress and key expiry. Read-only like everything
# here — the recorder owns the writes. DB absent -> error payload, never
# zeros.

_LF_DIR = ROOT / "data" / "liquidatefun"
_LF_COIN_ORDER = ("BTC", "ETH", "SOL")

# One-line descriptions for the dashboard cards (presentation only — the
# falsifiable hypotheses live in the prereg; these are the plain-language
# summaries of what each model does, per prereg §2 and the M6 spec §1).
_LF_MODEL_DESC = {
    # exact owner-specified sentences (audit 2026-12-23 item 5) — plain
    # Portuguese, one line each, no jargon
    "M1": "Segue os stops e targets à espera perto do preço.",
    "M2": "Segue o movimento depois de grandes liquidações.",
    "M3": "Aproveita diferenças no funding entre bolsas.",
    "M4": "IA que decide de 15 em 15 minutos.",
    "M5": "IA que cria e testa as próprias estratégias.",
    "M6": "IA que vigia o mercado ao minuto e decide de 5 em 5 minutos.",
}
_LF_ENDPOINT_TABLES = {
    "snapshot": "snapshot_cycles",
    "hl_orders": "hl_orders_cycles",
    "carry": "carry_cycles",
    "health": "health_cycles",
}
_LF_KEY_WARN_DAYS = 7


def _lf_budget_today() -> Dict[str, Any]:
    """The persistent counter written by the client itself — collect/m5/total
    plus the frozen caps. Missing file = zeros WITH a flag, not a crash:
    a recorder that never ran is a truthful state."""
    from src.research.liquidatefun.client import CONSUMER_CAPS, TOTAL_CAP
    path = _LF_DIR / "api_budget.json"
    out: Dict[str, Any] = {
        "caps": dict(CONSUMER_CAPS), "total_cap": TOTAL_CAP,
        "by_consumer": {k: 0 for k in CONSUMER_CAPS}, "total": 0,
        "present": False,
    }
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(state, dict) and isinstance(state.get("by_consumer"), dict):
            out["by_consumer"] = {k: int(state["by_consumer"].get(k, 0))
                                  for k in CONSUMER_CAPS}
            out["total"] = int(state.get("total", 0))
            out["date"] = state.get("date")
            out["present"] = True
    except Exception:  # noqa: BLE001 — absent/corrupt counter is not a dashboard crash
        pass
    return out


def _lf_storage(now_ms: int) -> Dict[str, Any]:
    """Owner directive 2026-12-19 (data diet): whole-directory footprint
    against the 500 MB cap, measured 3-day MB/day, alert/block flags.
    Read-only: measurements are written by the recorder's retention job,
    never from the dashboard."""
    from src.research.liquidatefun.retention import (
        StoragePathError, mb_per_day, storage_state)
    try:
        state = storage_state(_LF_DIR, now_ms)
    except StoragePathError as exc:
        # a broken measurement root must not take the dashboard bundle down —
        # surface it in the card instead (research itself fails closed in M5)
        return {"total_bytes": -1, "total_mb": -1, "pct": -1, "alert": True,
                "block_research": True, "mb_per_day": None,
                "mb_per_day_state": "erro", "error": str(exc)}
    rate = None
    con = _ro(_LF_DIR / "recorder.db", timeout=2.0)
    if con is not None:
        try:
            rate = mb_per_day(con, now_ms)
        except Exception:  # noqa: BLE001 — missing table on a young db is 'a medir'
            rate = None
        finally:
            con.close()
    state["mb_per_day"] = rate
    state["mb_per_day_state"] = "medido" if rate is not None else "a medir"
    return state


def build_liquidatefun_nav_payload(now_ms: Optional[int] = None,
                                   max_points: int = 240) -> Dict[str, Any]:
    """NAV chart + PnL waterfall payload for the Liquidate.Fun paper models.

    Two views over the same experiment truth (paper.db, read-only):

    - ``series``: per-model NAV trajectory ``[ts_ms, nav]`` downsampled to at
      most ``max_points`` evenly spaced points — enough for the SVG chart
      without shipping the whole table over the wire.
    - ``waterfall``: per-model PnL decomposition over non-dry closed trades —
      gross, fees (entry+exit), funding, net — so the owner sees WHERE the
      edge (or the bleed) lives. Fees and funding are reported as their
      signed drag (negative when they cost money).

    Missing/empty paper.db degrades to an explicit error state; a present DB
    never raises into the dashboard.
    """
    now = now_ms or int(time.time() * 1000)
    payload: Dict[str, Any] = {
        "state": "error", "state_detail": "paper.db ausente",
        "generated_ms": now,
        "series": {}, "waterfall": {},
    }
    db_path = _LF_DIR / "paper.db"
    con = _ro(db_path)
    if con is None:
        if db_path.exists():
            payload["state_detail"] = "paper.db ilegível ou bloqueada"
        return payload
    try:
        any_data = False
        for model in _LF_MODEL_ORDER:
            rows = con.execute(
                "SELECT ts_ms, nav FROM lf_nav WHERE model=? ORDER BY ts_ms",
                (model,)).fetchall()
            if len(rows) >= 2:
                step = max(1, len(rows) // max_points)
                sampled = rows[::step]
                if sampled[-1] is not rows[-1] and rows[-1] != sampled[-1]:
                    sampled.append(rows[-1])  # always end at the live edge
                payload["series"][model] = [
                    [int(r[0]), round(float(r[1]), 4)] for r in sampled]
                any_data = True
            wf = con.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(pnl_gross_usd),0) AS gross,"
                " COALESCE(SUM(entry_fee_usd + exit_fee_usd),0) AS fees,"
                " COALESCE(SUM(funding_usd),0) AS funding,"
                " COALESCE(SUM(pnl_net_usd),0) AS net"
                " FROM lf_trades WHERE model=? AND dry=0",
                (model,)).fetchone()
            if wf and wf[0]:
                payload["waterfall"][model] = {
                    "n_trades": int(wf[0]),
                    "gross": round(float(wf[1]), 4),
                    # fees are stored positive-as-cost: flip to signed drag
                    "fees": round(-float(wf[2]), 4),
                    # funding_usd is stored as signed COST (positive = paid;
                    # long pays positive funding — see paper.py close_position
                    # net = gross - fees - funding). Flip to signed drag so the
                    # waterfall reconciles: gross + fees + funding == net.
                    "funding": round(-float(wf[3]), 4),
                    "net": round(float(wf[4]), 4),
                }
                any_data = True
        if any_data:
            payload["state"] = "ok"
            payload["state_detail"] = "a ler paper.db"
        else:
            payload["state"] = "empty"
            payload["state_detail"] = "paper.db sem nav/trades ainda"
        return payload
    except sqlite3.Error as exc:
        logger.warning("liquidatefun_nav build failed: %s", exc)
        payload["state_detail"] = f"erro a ler paper.db: {type(exc).__name__}"
        return payload
    finally:
        con.close()


def build_liquidatefun_payload(now_ms: Optional[int] = None) -> Dict[str, Any]:
    """Card payload for the 'Liquidate.Fun · recolha' panel.

    Degrades honestly: missing DB -> state error with the reason; partial
    tables -> that fragment empty. Never invents zeros for missing data.
    """
    now = now_ms or int(time.time() * 1000)
    payload: Dict[str, Any] = {
        "state": "error", "state_detail": "recorder.db ausente",
        "generated_ms": now,
        "badge": "RECOLHA — sem trades",
        "budget": _lf_budget_today(),
        "endpoints": {}, "signals": {}, "calibration": {},
        "db_size_mb": None, "est_mb_per_day": None,
        "est_mb_per_day_state": "a medir", "measurement_span_h": None,
        "thetas": {"theta1": {}, "theta2": {}},
        "access_until": None, "key_days_left": None, "key_warn": False,
        "storage": _lf_storage(now),
    }
    db_path = _LF_DIR / "recorder.db"
    db_size_bytes = _lf_db_disk_bytes(db_path)
    if db_size_bytes is not None:
        payload["db_size_mb"] = round(db_size_bytes / 1e6, 2)
    con = _ro(db_path)
    if con is None:
        return payload
    try:
        day_ago = now - _MS_DAY
        try:
            from src.research.liquidatefun.models import load_thetas
            thetas = load_thetas(_LF_DIR / "thetas.json") or {"theta1": {}, "theta2": {}}
        except Exception:  # noqa: BLE001
            thetas = {"theta1": {}, "theta2": {}}
        payload["thetas"] = thetas
        # -- per-endpoint freshness + failure rates (24h) ----------------------
        endpoints: Dict[str, Any] = {}
        for name, table in _LF_ENDPOINT_TABLES.items():
            try:
                last = con.execute(
                    f"SELECT ts_fetch_ms, as_of, age_s, ok, cause FROM {table}"
                    f" ORDER BY ts_fetch_ms DESC LIMIT 1").fetchone()
                stats = con.execute(
                    f"SELECT COUNT(*) c,"
                    f" SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) failed,"
                    f" SUM(CASE WHEN alerts_json IS NOT NULL"
                    f"      AND alerts_json NOT IN ('', '[]') THEN 1 ELSE 0 END) alerted"
                    f" FROM {table} WHERE ts_fetch_ms >= ?",
                    (day_ago,)).fetchone()
                endpoints[name] = {
                    "last_ts_ms": int(last["ts_fetch_ms"]) if last else None,
                    "as_of": last["as_of"] if last else None,
                    "age_s": round(float(last["age_s"]), 1)
                             if last and last["age_s"] is not None else None,
                    "last_ok": bool(last["ok"]) if last else None,
                    "last_cause": last["cause"] if last else None,
                    "cycles_24h": int(stats["c"] or 0),
                    "failed_24h": int(stats["failed"] or 0),
                    "alerted_24h": int(stats["alerted"] or 0),
                    "pct_failed_24h": round(100.0 * (stats["failed"] or 0)
                                            / stats["c"], 1) if stats["c"] else None,
                    "pct_alerted_24h": round(100.0 * (stats["alerted"] or 0)
                                             / stats["c"], 1) if stats["c"] else None,
                }
            except Exception:  # noqa: BLE001 — one bad table must not kill the card
                endpoints[name] = {"cycles_24h": 0, "error": True}
        payload["endpoints"] = endpoints

        # -- live signals + 24h series per coin --------------------------------
        signals: Dict[str, Any] = {}
        for coin in _LF_COIN_ORDER:
            try:
                latest: Dict[str, Any] = {}
                for col in ("s1", "s2", "s3"):
                    row = con.execute(
                        f"SELECT ts_ms, {col} v FROM signals"
                        f" WHERE coin=? AND {col} IS NOT NULL"
                        f" ORDER BY ts_ms DESC LIMIT 1", (coin,)).fetchone()
                    latest[col] = (round(float(row["v"]), 8) if row else None)
                    latest[f"{col}_ts_ms"] = int(row["ts_ms"]) if row else None
                series_rows = con.execute(
                    "SELECT ts_ms, s1, s2, s3 FROM signals"
                    " WHERE coin=? AND ts_ms >= ? ORDER BY ts_ms",
                    (coin, day_ago)).fetchall()
                series: Dict[str, List[Tuple[int, float]]] = {"s1": [], "s2": [], "s3": []}
                for r in series_rows:
                    for col in series:
                        if r[col] is not None:
                            series[col].append((int(r["ts_ms"]), round(float(r[col]), 8)))
                signals[coin] = {
                    **latest,
                    "theta1": thetas.get("theta1", {}).get(coin),
                    "theta2": thetas.get("theta2", {}).get(coin),
                    "series": {k: _downsample(v) for k, v in series.items()},
                }
            except Exception:  # noqa: BLE001
                signals[coin] = {"error": True}
        payload["signals"] = signals

        # -- key expiry from the freshest health row ----------------------------
        try:
            row = con.execute(
                "SELECT access_until FROM health_cycles"
                " WHERE access_until IS NOT NULL"
                " ORDER BY ts_fetch_ms DESC LIMIT 1").fetchone()
            if row and row["access_until"]:
                payload["access_until"] = row["access_until"]
                try:
                    expiry = datetime.strptime(
                        str(row["access_until"])[:10], "%Y-%m-%d").replace(
                        tzinfo=timezone.utc)
                    days = (expiry.timestamp() * 1000 - now) / _MS_DAY
                    payload["key_days_left"] = round(days, 1)
                    payload["key_warn"] = days < _LF_KEY_WARN_DAYS
                except (ValueError, TypeError):
                    pass
        except Exception:  # noqa: BLE001
            pass

        # -- MB/day: real DB footprint divided by wall time elapsed since the
        # first retained row. Counting rows × guessed bytes underestimated by
        # orders of magnitude; under one hour the rate is still noise, so the
        # card says "a medir" instead of pretending precision.
        try:
            first_ts: Optional[int] = None
            latest_ts: Optional[int] = None
            for table in _LF_ENDPOINT_TABLES.values():
                r = con.execute(
                    f"SELECT MIN(ts_fetch_ms) first_ts, MAX(ts_fetch_ms) last_ts"
                    f" FROM {table}").fetchone()
                if r and r["first_ts"] is not None:
                    first_ts = int(r["first_ts"]) if first_ts is None else min(
                        first_ts, int(r["first_ts"]))
                    latest_ts = int(r["last_ts"]) if latest_ts is None else max(
                        latest_ts, int(r["last_ts"]))
            r = con.execute(
                "SELECT MIN(ts_ms) first_ts, MAX(ts_ms) last_ts FROM signals").fetchone()
            if r and r["first_ts"] is not None:
                first_ts = int(r["first_ts"]) if first_ts is None else min(
                    first_ts, int(r["first_ts"]))
                latest_ts = int(r["last_ts"]) if latest_ts is None else max(
                    latest_ts, int(r["last_ts"]))
            if first_ts is not None and latest_ts is not None:
                elapsed_ms = max(0, now - first_ts)
                payload["measurement_span_h"] = round(elapsed_ms / 3_600_000, 2)
                if elapsed_ms >= 3_600_000 and db_size_bytes is not None:
                    payload["est_mb_per_day"] = round(
                        (db_size_bytes / 1e6) * _MS_DAY / elapsed_ms, 2)
                    payload["est_mb_per_day_state"] = "medido"
        except Exception:  # noqa: BLE001
            pass

        # -- calibration progress (shares the fixed rule, read-only) -----------
        try:
            from src.research.liquidatefun.calibration import progress_snapshot
            payload["calibration"] = progress_snapshot(db_path, now)
        except Exception as exc:  # noqa: BLE001
            payload["calibration"] = {"error": type(exc).__name__}

        # -- aggregate state ------------------------------------------------------
        snap = endpoints.get("snapshot", {})
        last_ts = snap.get("last_ts_ms")
        if last_ts is None:
            payload["state"], payload["state_detail"] = "error", "sem ciclos gravados"
        elif now - last_ts > 20 * 60_000:
            payload["state"] = "error"
            payload["state_detail"] = f"recolha parada há {int((now - last_ts) / 60_000)}m"
        else:
            payload["state"] = "running"
            payload["state_detail"] = "a recolher"
        return payload
    except Exception:  # noqa: BLE001
        return payload
    finally:
        con.close()
