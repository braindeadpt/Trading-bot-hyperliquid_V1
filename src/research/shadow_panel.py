"""Shadow scoreboard API helpers for the dashboard (read-only)."""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.exchanges.liquidation_event import is_real_liquidation_source
from src.research.shadow_outcome_evaluator import (
    IDEALIZED_FILL_DISCLAIMER,
    VARIANT_CONFIRM_SUFFIX,
    VARIANT_PHASE08_SHADOW,
    VARIANT_PHASE08_SHADOW_MAKER,
    scoreboard_key,
)
from src.research.shadow_recorder import ShadowRecorder
from src.data.research_database import ResearchDatabase
from src.utils.config import Config, get_trading_symbols, load_config

ROOT = Path(__file__).resolve().parents[2]
GATE_ARTIFACTS = ROOT / "data" / "backtests" / "parity_diag"
MIN_TRADES_FOR_GATE = 30
MIN_INDEP_FOR_CI = 30
PF_CI_BOOTSTRAP_RUNS = 2000
QUARTER_MS = 90 * 86400 * 1000


def bootstrap_profit_factor_ci(
    net_returns: Sequence[float],
    *,
    n_runs: int = PF_CI_BOOTSTRAP_RUNS,
    seed: int = 0,
) -> Optional[Tuple[float, float]]:
    """95% bootstrap CI of the profit factor over independent net returns.

    Resamples ``net_returns`` with replacement (fixed seed → deterministic
    panel) and returns the (p2.5, p97.5) percentiles of the resampled PF.
    PF = sum(wins) / |sum(losses)|; a resample with no losses is treated as
    +inf (excluded from the percentile bounds, consistent with the point
    estimate convention elsewhere).
    """
    vals = [float(v) for v in net_returns]
    n = len(vals)
    if n < MIN_INDEP_FOR_CI:
        return None
    rng = random.Random(seed)
    pfs: List[float] = []
    for _ in range(n_runs):
        gp = 0.0
        gl = 0.0
        for _i in range(n):
            r = vals[rng.randrange(n)]
            if r > 0:
                gp += r
            elif r < 0:
                gl -= r
        if gl <= 0:
            continue  # all-win resample → PF=inf, unbounded
        pfs.append(gp / gl)
    if not pfs:
        return None
    pfs.sort()
    lo = pfs[int(0.025 * (len(pfs) - 1))]
    hi = pfs[int(0.975 * (len(pfs) - 1))]
    return (lo, hi)


def _independent_net_returns(board: Optional[Dict[str, Any]]) -> List[float]:
    """net_r_multiple per persisted independent outcome (compact rows)."""
    rows = (board or {}).get("independent_outcomes") or []
    out: List[float] = []
    for r in rows:
        try:
            out.append(float(r[4]))
        except (TypeError, IndexError, ValueError):
            continue
    return out


def _load_persisted_boards(
    cfg: Config,
) -> Optional[tuple]:
    """Read the newest persisted scoreboard batch (``shadow_outcome_scoreboards``).

    Returns ``(boards, evaluated_at_ms)`` where ``boards`` is keyed
    ``strategy::variant`` exactly like ``run_evaluation(...)["strategies"]``,
    or ``None`` when no batch exists yet (table empty/missing/unreadable —
    the caller surfaces an explicit "evaluation pending" state instead of
    ever running the evaluator in-process).
    """
    rdb = None
    try:
        rdb = ResearchDatabase(
            ResearchDatabase.resolve_path(cfg), read_only=True
        )
        conn = rdb._conn()
        try:
            row = conn.execute(
                "SELECT MAX(evaluated_at_ms) AS ts "
                "FROM shadow_outcome_scoreboards"
            ).fetchone()
        except Exception:  # noqa: BLE001 — table may not exist yet
            return None
        ts = int(row["ts"]) if row and row["ts"] is not None else None
        if ts is None:
            return None
        rows = conn.execute(
            "SELECT metrics_json FROM shadow_outcome_scoreboards "
            "WHERE evaluated_at_ms = ?",
            (ts,),
        ).fetchall()
        boards: Dict[str, Any] = {}
        for r in rows:
            try:
                d = json.loads(r["metrics_json"])
            except Exception:  # noqa: BLE001 — skip a corrupt row, keep rest
                continue
            boards[scoreboard_key(str(d.get("strategy")),
                                  str(d.get("variant") or VARIANT_PHASE08_SHADOW))] = d
        return (boards, ts) if boards else None
    except Exception:  # noqa: BLE001 — research DB missing/unreadable
        return None
    finally:
        if rdb is not None:
            try:
                rdb.close()
            except Exception:  # noqa: BLE001
                pass


def _load_gate_verdict(strategy: str) -> Optional[Dict[str, Any]]:
    """Best-effort last known gate result from parity_diag artifacts."""
    # Prefer dedicated gate file, then portfolio latest table
    gate_path = GATE_ARTIFACTS / f"baseline_gate_{strategy}.json"
    if gate_path.exists():
        try:
            data = json.loads(gate_path.read_text(encoding="utf-8"))
            folds = data.get("folds") or {}
            # Prefer any PASS, else first fold with gate
            best = None
            for fr in folds.values():
                g = fr.get("gate") or {}
                if g.get("verdict") == "PASS":
                    return {
                        "verdict": "PASS",
                        "reason": g.get("reason"),
                        "failed_conditions": g.get("failed_conditions") or [],
                        "fold": fr.get("fold") or fr.get("window"),
                        "n_trades": g.get("n_trades"),
                        "pf_percentile": g.get("pf_percentile"),
                        "source": str(gate_path.name),
                    }
                if best is None and g:
                    best = {
                        "verdict": g.get("verdict"),
                        "reason": g.get("reason"),
                        "failed_conditions": g.get("failed_conditions") or [],
                        "fold": fr.get("fold") or fr.get("window"),
                        "n_trades": g.get("n_trades"),
                        "pf_percentile": g.get("pf_percentile"),
                        "source": str(gate_path.name),
                    }
            if best:
                return best
        except (OSError, json.JSONDecodeError, TypeError):
            pass

    latest = GATE_ARTIFACTS / "baseline_portfolio_battery_latest.json"
    if latest.exists():
        try:
            data = json.loads(latest.read_text(encoding="utf-8"))
            rows = [
                r
                for r in (data.get("table") or [])
                if r.get("strategy") == strategy
            ]
            if not rows:
                return None
            # Prefer FAIL/PASS over INCONCLUSIVE if mixed
            for pref in ("PASS", "FAIL", "INCONCLUSIVE"):
                for r in rows:
                    if r.get("verdict") == pref:
                        return {
                            "verdict": pref,
                            "reason": r.get("reason"),
                            "failed_conditions": r.get("failed_conditions") or [],
                            "fold": r.get("fold"),
                            "n_trades": r.get("n_trades"),
                            "pf_percentile": r.get("B1_pf_pctile"),
                            "source": "baseline_portfolio_battery_latest.json",
                        }
        except (OSError, json.JSONDecodeError, TypeError):
            pass
    return None


def _count_signals(
    recorder: ShadowRecorder,
    strategy: str,
    *,
    since_ms: Optional[int],
) -> int:
    return recorder.count_decisions(
        strategy=strategy,
        since_ms=since_ms,
        would_enter_only=True,
    )


def _liquidation_provenance(
    config: Config,
    symbol: str = "BTC",
) -> Optional[str]:
    """Best-effort provenance of replayed liquidation rows in the research DB.

    Mirrors the feed-requirements classifier (real venue rows = production
    grade; proxy synthesis = candle+OI heuristic) so the dashboard tier
    matches what a strict-research replay would decide — without running the
    full data contract. Returns None when the research DB is missing/unreadable
    (panel falls back to the hardcoded tier).
    """
    db = None
    try:
        from src.data.research_database import ResearchDatabase

        db = ResearchDatabase.open(config, read_only=True)
        rows = db.get_liquidation_events(symbol, limit=200)
        if not rows:
            return "none"
        n_real = sum(1 for r in rows if is_real_liquidation_source(r.get("source")))
        n_proxy = len(rows) - n_real
        if n_real > 0 and n_proxy > 0:
            return "mixed"
        if n_real > 0:
            return "real"
        return "proxy"
    except Exception:  # noqa: BLE001 — provenance is best-effort
        return None
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def build_shadow_panel_payload(
    *,
    shadow_names: List[str],
    config: Optional[Config] = None,
    evaluate: bool = True,
) -> Dict[str, Any]:
    """Assemble per-shadow strategy stats for ``/api/shadow_panel``."""
    cfg = config or load_config(ROOT / "config" / "settings.yaml")
    # Read-only research handle — a missing/unresolvable DB (e.g. no
    # research.database.path on this host) must not 500 the panel. The
    # connection is lazy, so force it inside the guard.
    rdb: Optional[ResearchDatabase] = None
    recorder: Optional[ShadowRecorder] = None
    try:
        rdb = ResearchDatabase.open(cfg, read_only=True)
        rdb._conn()
        recorder = ShadowRecorder(db=rdb)
    except Exception:  # noqa: BLE001 — counts below degrade to zero
        if rdb is not None:
            try:
                rdb.close()
            except Exception:  # noqa: BLE001
                pass
            rdb = None
        recorder = None
    now_ms = int(time.time() * 1000)
    day_ms = now_ms - 86400 * 1000
    week_ms = now_ms - 7 * 86400 * 1000
    quarter_ms = now_ms - QUARTER_MS

    boards: Dict[str, Any] = {}
    evaluated_at_ms: Optional[int] = None
    if evaluate:
        # The heavy evaluation runs out-of-process (hourly scheduled CLI with
        # --persist). The panel only reads the newest persisted batch — never
        # falls back to an in-process run_evaluation (that path materializes
        # ~1.3M objects per call inside the trading process).
        latest = _load_persisted_boards(cfg)
        if latest is not None:
            boards, evaluated_at_ms = latest

    try:
        counts = (
            recorder.count_decisions_by_strategy(
                strategies=shadow_names,
                day_ms=day_ms,
                week_ms=week_ms,
                quarter_ms=quarter_ms,
                would_enter_only=True,
            )
            if recorder is not None
            else {
                n: {"today": 0, "7d": 0, "90d": 0, "total": 0}
                for n in shadow_names
            }
        )
    finally:
        if rdb is not None:
            try:
                rdb.close()
            except Exception:  # noqa: BLE001
                pass

    rows: List[Dict[str, Any]] = []
    for name in shadow_names:
        bucket = counts.get(name) or {
            "today": 0,
            "7d": 0,
            "90d": 0,
            "total": 0,
        }
        n_today = int(bucket["today"])
        n_7d = int(bucket["7d"])
        n_total = int(bucket["total"])
        n_quarter = int(bucket["90d"])

        board = None
        maker_board = None
        confirm_board = None
        if isinstance(boards, dict):
            board = boards.get(f"{name}::phase08_shadow")
            maker_board = boards.get(
                scoreboard_key(name, VARIANT_PHASE08_SHADOW_MAKER)
            )
            # Preregistered confirmation samples (e.g. VWAPDeviation
            # iv_gate_shadow) surface as ``<variant>#confirm`` boards —
            # counts only while sealed (no-peeking rule).
            for k, v in boards.items():
                if (
                    isinstance(v, dict)
                    and v.get("strategy") == name
                    and str(v.get("variant") or "").endswith(
                        VARIANT_CONFIRM_SUFFIX
                    )
                ):
                    confirm_board = v
                    break
            if board is None:
                # boards keys may be scoreboard_key already
                for k, v in boards.items():
                    if isinstance(v, dict) and v.get("strategy") == name:
                        if v.get("variant") in (None, "phase08_shadow"):
                            board = v
                            break

        # Independent (non-overlapping) outcomes are the gate-meaningful
        # count — re-emitted decisions while a position is open are one
        # market episode, not independent trades. Fall back to the raw
        # evaluated count for boards persisted before this field existed.
        n_indep = int(
            (board or {}).get("n_independent")
            or (board or {}).get("n_evaluated")
            or 0
        )
        n_hyp = int((board or {}).get("n_evaluated") or 0)
        gate = _load_gate_verdict(name)

        # Progress: prefer hypothetical independent count; else raw signal count
        progress_n = n_indep if n_indep > 0 else n_quarter
        freq_insufficient = n_quarter < MIN_TRADES_FOR_GATE

        fidelity = "tier_a_hl_ohlc"
        if name in (
            "CVDOrderFlow",
            "LeadLag",
            "LiquidationCatcher",
            "FundingArbitrage",
            "FundingMomentum",
            "SpotPerpCarry",
        ):
            fidelity = "tier_b_missing_or_proxy"
        # Liquidation provenance (only for strategies whose Tier-A feed map
        # requires LIQUIDATION) — derived from the research DB, not hardcoded,
        # so the panel mirrors what strict-research replay would refuse/accept.
        liquidation_provenance: Optional[str] = None
        if name == "LiquidationCatcher":
            liquidation_provenance = _liquidation_provenance(cfg)
            if liquidation_provenance == "real" or liquidation_provenance == "mixed":
                fidelity = "tier_a_hl_liquidation"
            elif liquidation_provenance == "proxy":
                fidelity = "tier_b_liquidation_proxy_not_production"
            elif liquidation_provenance == "none":
                fidelity = "tier_b_missing_liquidation"
            # None (research DB unreadable) keeps the hardcoded tier_b fallback
        note = None

        rows.append(
            {
                "strategy": name,
                "signals_today": n_today,
                "signals_7d": n_7d,
                "signals_total": n_total,
                "signals_90d": n_quarter,
                "hypothetical_trades_closed": n_hyp,
                # Raw evaluated decisions (pre-dedup clusters) — "raw_n" in
                # the compact board. Sealed boards still expose counts.
                "n_decisions": (board or {}).get("n_decisions"),
                "n_independent": (board or {}).get("n_independent"),
                # Cross-symbol effective n — overlapping [entry, exit]
                # windows merge into one episode. Informational; gates
                # keep reading n_independent.
                "n_clustered": (board or {}).get("n_clustered"),
                "hypothetical_win_rate": (board or {}).get("win_rate"),
                "hypothetical_expectancy_r": (board or {}).get("expectancy_r"),
                "hypothetical_pnl_pct": (board or {}).get(
                    "gross_hypothetical_pnl_pct"
                ),
                "hypothetical_profit_factor": (board or {}).get("profit_factor"),
                "net_expectancy_r": (board or {}).get("net_expectancy_r"),
                "net_pnl_pct": (board or {}).get("net_hypothetical_pnl_pct"),
                "net_profit_factor": (board or {}).get("net_profit_factor"),
                # 95% bootstrap CI on net PF over independent outcomes —
                # None when n_indep < MIN_INDEP_FOR_CI or the board is
                # sealed (sealed boards never persist per-outcome rows).
                "net_pf_ci95": bootstrap_profit_factor_ci(
                    _independent_net_returns(board)
                ),
                "mean_fee_cost_pct": (board or {}).get("mean_fee_cost_pct"),
                "mean_funding_coverage": (board or {}).get("mean_funding_coverage"),
                "funding_coverage_ok": (board or {}).get("funding_coverage_ok"),
                "cost_model_label": (board or {}).get("cost_model_label"),
                "gate_progress_n": progress_n,
                "gate_progress_target": MIN_TRADES_FOR_GATE,
                "gate_progress_pct": min(
                    100.0, 100.0 * progress_n / MIN_TRADES_FOR_GATE
                ),
                "frequency_insufficient_90d": freq_insufficient,
                # Maker-entry research counterfactual (phase08_shadow_maker
                # boards persisted by the scheduled evaluator). fill_rate =
                # fraction of signals whose limit would have executed.
                "maker_n_evaluated": (maker_board or {}).get("n_evaluated"),
                "maker_n_independent": (maker_board or {}).get("n_independent"),
                "maker_n_clustered": (maker_board or {}).get("n_clustered"),
                "maker_fill_rate": (
                    (maker_board or {}).get("n_evaluated") is not None
                    and (maker_board or {}).get("n_decisions")
                    and round(
                        maker_board["n_evaluated"] / maker_board["n_decisions"],
                        3,
                    )
                    or None
                ),
                "maker_net_pf": (maker_board or {}).get("net_profit_factor"),
                "maker_net_expectancy_r": (maker_board or {}).get(
                    "net_expectancy_r"
                ),
                # Preregistered confirmation sample — deliberately exposes
                # ONLY the independent count while sealed; metrics exist
                # nowhere in this payload until the final read.
                "confirmation": (
                    {
                        "variant": confirm_board.get("variant"),
                        "n_independent": confirm_board.get("n_independent"),
                        "n_clustered": confirm_board.get("n_clustered"),
                        "target": confirm_board.get("confirmation_min_indep"),
                        "sealed": bool(confirm_board.get("sealed")),
                        "expiry_ms": confirm_board.get(
                            "confirmation_expiry_ms"
                        ),
                        "expired": bool(
                            confirm_board.get("confirmation_expired")
                        ),
                    }
                    if confirm_board
                    else None
                ),
                "maker_skips": (maker_board or {}).get("skip_reasons"),
                "last_gate": gate,
                "fidelity_tier": fidelity,
                "fidelity_note": note,
                "liquidation_provenance": liquidation_provenance,
            }
        )

    eval_age_minutes: Optional[float] = None
    if evaluated_at_ms is not None:
        eval_age_minutes = round((now_ms - evaluated_at_ms) / 60000.0, 1)
    return {
        "disclaimer": IDEALIZED_FILL_DISCLAIMER,
        "min_trades_for_gate": MIN_TRADES_FOR_GATE,
        "generated_ms": now_ms,
        "rows": rows,
        # Age of the persisted evaluation batch — the hypothetical columns are
        # up to ~1h stale by design (scheduled out-of-process evaluation).
        "evaluated_at_ms": evaluated_at_ms,
        "eval_age_minutes": eval_age_minutes,
        "evaluation_pending": bool(evaluate) and evaluated_at_ms is None,
    }
