"""Liquidate.Fun models M1–M3 — pure decision functions, exactly the frozen
prereg (notes/liquidatefun-experiment-prereg-2026-11-27.md §1/§2).

- M1: ``S1 >= +theta1[coin]`` → long; ``S1 <= -theta1[coin]`` → short.
  Evaluated every 5 min.
- M2: ``S2 >= +theta2[coin]`` → SHORT; ``S2 <= -theta2[coin]`` → LONG
  (continuation — the inversion is the frozen hypothesis, never flipped
  after data). Every 5 min.
- M3: ``S3 >= +0,00005`` → short; ``S3 <= -0,00005`` → long. Once per hour.

UNITS — the trap the owner flagged: the prereg writes the M3 threshold as
the FRACTION 0,00005 (= 0,005% per 8h). Everything in the pipeline —
``rate_8h_pct`` in carry payloads, the ``s3`` column in the recorder —
is in PERCENT units. This module therefore compares in percent:
``M3_THRESHOLD_PCT = 0.005`` pct IS fraction 0,00005. Both spellings are
pinned here and tested against real probe values.

theta1/theta2 are not constants: they come from the versioned
``data/liquidatefun/thetas.json`` produced by warmup calibration + owner
amendment. Without it M1/M2 stay ``awaiting_calibration`` — no positions.

Every function is total: degenerate inputs yield None, never exceptions.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Frozen constants — prereg §1/§2
# ---------------------------------------------------------------------------

#: M3 dispersion threshold in PERCENT units: 0,005% per 8h — identically the
#: prereg's fraction 0,00005. Pinned by conversion test against probe values.
M3_THRESHOLD_PCT: float = 0.005
M3_THRESHOLD_FRAC: float = 0.00005  # same number, fraction spelling — docs only

#: Minimum venues required for M3 (prereg §1): Hyperliquid + at least two
#: other venues in the median, else no decision.
M3_MIN_OTHER_VENUES: int = 2

#: Freshness windows per source (prereg §2, Revisão 3), milliseconds.
FRESHNESS_HL_ORDERS_MS: int = 30 * 60 * 1000   # 30 min — endpoint+collect cadence
FRESHNESS_SNAPSHOT_MS: int = 15 * 60 * 1000    # 15 min — collect 10 + 5 margin
FRESHNESS_CARRY_MS: int = 10 * 60 * 1000       # M3: 10 min after the hourly collection
# Emenda 1 — 2026-12-19: M4's fixed lf_agent_input_v1 package accepts one
# hourly carry collection plus 10 minutes of margin. M3 keeps the 10-minute
# rule above; this constant is not used by M1–M3.
FRESHNESS_CARRY_AGENT_MS: int = 70 * 60 * 1000
FRESHNESS_MID_MS: int = 60 * 1000              # 60 s at decision time

#: Execution constants (prereg §3) — shared by the ledger, pinned here once.
CAPITAL_PER_MODEL_USD: float = 10_000.0
NOTIONAL_USD: float = 1_000.0
SLIPPAGE_PCT: float = 0.020          # against the position, entry and exits
TAKER_FEE_PCT: float = 0.045         # HL tier-0 per side
STOP_LOSS_PCT: float = 1.0
TAKE_PROFIT_PCT: float = 1.5
TIME_EXIT_H: float = 4.0

#: Kill criteria (prereg §4).
KILL_N_INDEP: int = 100
KILL_PF_NET: float = 1.0
KILL_DD_FRAC: float = 0.25           # of the 10k allocated capital

MODELS: tuple = ("M1", "M2", "M3")
COINS: tuple = ("BTC", "ETH", "SOL")

THETAS_PATH = Path("data/liquidatefun/thetas.json")
EXPERIMENT_START_PATH = Path("data/liquidatefun/experiment_start.json")


# ---------------------------------------------------------------------------
# Pure direction decisions
# ---------------------------------------------------------------------------

def decide_m1(s1: Optional[float], theta1: Optional[float]) -> Optional[str]:
    """M1 — order-flow imbalance continuation. None = no entry."""
    if s1 is None or theta1 is None or theta1 <= 0:
        return None
    if s1 >= theta1:
        return "long"
    if s1 <= -theta1:
        return "short"
    return None


def decide_m2(s2: Optional[float], theta2: Optional[float]) -> Optional[str]:
    """M2 — liquidation imbalance CONTINUATION: positive imbalance (long
    liquidations dominating = forced selling) → SHORT. The inversion versus
    the naive reading is the frozen hypothesis — never flipped after data."""
    if s2 is None or theta2 is None or theta2 <= 0:
        return None
    if s2 >= theta2:
        return "short"
    if s2 <= -theta2:
        return "long"
    return None


def decide_m3(s3_pct: Optional[float],
              threshold_pct: float = M3_THRESHOLD_PCT) -> Optional[str]:
    """M3 — funding dispersion premium convergence.

    ``s3_pct`` is in PERCENT units (the pipeline scale). The frozen
    threshold 0,00005 is a fraction; here it is 0,005 pct — identical
    quantity. Positive dispersion → short HL; negative → long HL.
    """
    if s3_pct is None:
        return None
    if s3_pct >= threshold_pct:
        return "short"
    if s3_pct <= -threshold_pct:
        return "long"
    return None


# ---------------------------------------------------------------------------
# thetas.json — the calibration gate for M1/M2
# ---------------------------------------------------------------------------

def load_thetas(path: Path = THETAS_PATH) -> Optional[Dict[str, Dict[str, float]]]:
    """Load versioned thetas. Returns ``{"theta1": {coin: v}, "theta2": ...}``
    or None when absent/invalid — never raises, never invents values.
    Positive numbers only; non-positive or non-numeric entries are dropped
    per coin (a partial file leaves only some coins calibrated)."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:  # corrupt json — same as absent, but logged
        logger.warning("thetas.json unreadable (%s) — awaiting_calibration",
                       type(exc).__name__)
        return None
    if not isinstance(raw, dict):
        return None
    out: Dict[str, Dict[str, float]] = {"theta1": {}, "theta2": {}}
    for key in ("theta1", "theta2"):
        block = raw.get(key)
        if not isinstance(block, dict):
            continue
        for coin, value in block.items():
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)) and value > 0:
                out[key][str(coin)] = float(value)
    return out


def theta_for(thetas: Optional[Dict[str, Dict[str, float]]],
              model: str, coin: str) -> Optional[float]:
    """The calibrated theta for one model+coin, or None — None means
    ``awaiting_calibration`` and the model must not open positions."""
    if thetas is None:
        return None
    key = "theta1" if model == "M1" else "theta2"
    return thetas.get(key, {}).get(coin)


# ---------------------------------------------------------------------------
# experiment_start.json — the owner's start gate (prereg §4 calendar)
# ---------------------------------------------------------------------------

def parse_window_end_ms(value: Any) -> Optional[int]:
    """ISO-UTC window_end → unix ms. Accepts a full datetime with explicit
    UTC offset ("2027-02-07T00:00:00Z" or "+00:00") or a bare date
    ("2027-02-07" = midnight UTC). Naive datetimes and unparseable values
    refuse — the gate never guesses a timezone."""
    if not isinstance(value, str) or not value.strip():
        return None
    from datetime import datetime, timezone
    text = value.strip()
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                return None
    except (ValueError, TypeError):
        return None
    return int(dt.timestamp() * 1000)


def experiment_window_end_ms(path: Path = EXPERIMENT_START_PATH) -> Optional[int]:
    """The window_end of the owner-written start file in unix ms, or None
    when absent/unparseable — the single parse both gates share."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    return parse_window_end_ms(raw.get("window_end"))


def experiment_started(path: Path = EXPERIMENT_START_PATH) -> bool:
    """True only when the owner-written start file exists AND carries a
    valid ``window_end`` (ISO UTC). Without it the experiment runs dry:
    decisions are recorded, no positions open, and the clock has not
    started. (Owner directive 2026-12-19: ``window_end`` replaces the
    pre-Emenda-2 ``annual_plan_active`` — there is no annual plan before
    the verdict, so that key could never be written truthfully.)"""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(raw, dict):
        return False
    # the file must carry the date and the amendment commit — an empty
    # confirmation is not a confirmation
    if not raw.get("start_date") or not raw.get("amendment_commit"):
        return False
    if parse_window_end_ms(raw.get("window_end")) is None:
        return False
    return True


def entries_open(path: Path = EXPERIMENT_START_PATH, now_ms: Optional[int] = None) -> bool:
    """True while the experiment window is open for NEW positions: the
    start file is valid AND now < window_end. After window_end M1–M5 open
    nothing — open positions still close by the normal SL/TP/hold rules
    (owner directive 2026-12-19; formal definition in Emenda 3)."""
    import time as _time
    now = int(now_ms) if now_ms is not None else int(_time.time() * 1000)
    if not experiment_started(path):
        return False
    end = experiment_window_end_ms(path)
    return end is not None and now < end
