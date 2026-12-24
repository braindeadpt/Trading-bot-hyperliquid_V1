"""M5 strategy spec — closed declarative JSON schema, versioned.

Phase 6 contract (plan §FASE 6 + owner directive 2026-12-19): the M5 agent
may only ever emit a declarative spec — NEVER code. There is no eval, no
exec, no compile, no dynamic import anywhere in the spec pipeline: a spec
is data, validated against the closed schema here, and the deterministic
interpreter in ``engine.py`` is the only executor.

Closed bounds (owner directive):
- coins: non-empty subset of BTC/ETH/SOL;
- cadence >= 5 minutes and a multiple of 5 (the trading loop grid);
- stop-loss 0.3–3.0 %, take-profit 0.3–6.0 %, hold 0.25–24 h;
- features restricted to the closed registry in ``features.py``;
- operators and thresholds numeric, from the closed operator set.

An invalid spec is never activated: the previous one stays and the
rejection is recorded (fail-closed).
"""
from __future__ import annotations

import hashlib
import json
import math
from numbers import Real
from typing import Any, Dict, List, Optional, Tuple

SPEC_VERSION = "m5_spec_v1"
COINS_ALLOWED = ("BTC", "ETH", "SOL")
OPERATORS = ("gt", "gte", "lt", "lte", "abs_gte", "abs_lte")
LOGICS = ("all", "any")
SIDES = ("long", "short")

MIN_CADENCE_MINUTES = 5
CADENCE_STEP_MINUTES = 5
MAX_CADENCE_MINUTES = 24 * 60
SL_PCT_MIN, SL_PCT_MAX = 0.3, 3.0
TP_PCT_MIN, TP_PCT_MAX = 0.3, 6.0
HOLD_H_MIN, HOLD_H_MAX = 0.25, 24.0
MAX_CONDITIONS_PER_SIDE = 6
MAX_NAME_CHARS = 80
MAX_THRESHOLD_ABS = 1e12

SPEC_KEYSET = {"spec_version", "name", "coins", "cadence_minutes",
               "entries", "exit"}
EXIT_KEYSET = {"sl_pct", "tp_pct", "hold_hours"}
COND_KEYSET = {"feature", "op", "value"}


def canonical_json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def spec_sha256(spec: Dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(spec).encode("utf-8")).hexdigest()


def _is_num(value: Any) -> bool:
    return isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)


def validate_spec(raw: Any, feature_names: Tuple[str, ...]) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Validate one spec document against the closed schema.

    Returns ``(spec, [])`` when valid — with numeric fields normalized to
    float — or ``(None, causes)``. Total function: never raises, every
    malformed input is a cause list, never an exception escape.
    """
    causes: List[str] = []
    if not isinstance(raw, dict):
        return None, ["spec_not_an_object"]
    extra = set(raw.keys()) - SPEC_KEYSET
    if extra:
        causes.append(f"unknown_keys:{sorted(extra)}")
    missing = SPEC_KEYSET - set(raw.keys())
    if missing:
        causes.append(f"missing_keys:{sorted(missing)}")
    if causes:
        return None, causes

    if raw.get("spec_version") != SPEC_VERSION:
        causes.append(f"bad_spec_version:{raw.get('spec_version')!r}")

    name = raw.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME_CHARS:
        causes.append("bad_name")
    elif not all(ord(c) < 128 for c in name):
        causes.append("name_not_ascii")

    coins = raw.get("coins")
    if (not isinstance(coins, list) or not coins
            or any(c not in COINS_ALLOWED for c in coins)
            or len(set(coins)) != len(coins)):
        causes.append("bad_coins")

    cadence = raw.get("cadence_minutes")
    if not isinstance(cadence, int) or isinstance(cadence, bool):
        causes.append("bad_cadence_type")
    elif cadence < MIN_CADENCE_MINUTES or cadence > MAX_CADENCE_MINUTES \
            or cadence % CADENCE_STEP_MINUTES != 0:
        causes.append(f"bad_cadence_value:{cadence}")

    exits = raw.get("exit")
    sl_pct = tp_pct = hold_hours = None
    if not isinstance(exits, dict) or set(exits.keys()) != EXIT_KEYSET:
        causes.append("bad_exit_keys")
    else:
        sl_pct, tp_pct, hold_hours = (exits.get("sl_pct"), exits.get("tp_pct"),
                                      exits.get("hold_hours"))
        if not _is_num(sl_pct) or not (SL_PCT_MIN <= float(sl_pct) <= SL_PCT_MAX):
            causes.append(f"sl_out_of_bounds:{sl_pct!r}")
        if not _is_num(tp_pct) or not (TP_PCT_MIN <= float(tp_pct) <= TP_PCT_MAX):
            causes.append(f"tp_out_of_bounds:{tp_pct!r}")
        if not _is_num(hold_hours) or not (HOLD_H_MIN <= float(hold_hours) <= HOLD_H_MAX):
            causes.append(f"hold_out_of_bounds:{hold_hours!r}")

    entries = raw.get("entries")
    n_conditions_total = 0
    sides_out: Dict[str, Any] = {}
    if not isinstance(entries, dict):
        causes.append("bad_entries_object")
    else:
        unknown_sides = set(entries.keys()) - set(SIDES)
        if unknown_sides:
            causes.append(f"unknown_sides:{sorted(unknown_sides)}")
        for side in SIDES:
            block = entries.get(side)
            if block is None:
                sides_out[side] = None  # side absent — never trades that way
                continue
            if not isinstance(block, dict) or set(block.keys()) != {"logic", "conditions"}:
                causes.append(f"bad_{side}_keys")
                continue
            logic = block.get("logic")
            conds = block.get("conditions")
            if logic not in LOGICS:
                causes.append(f"bad_{side}_logic:{logic!r}")
                continue
            if not isinstance(conds, list) or len(conds) == 0:
                causes.append(f"empty_{side}_conditions")
                continue
            if len(conds) > MAX_CONDITIONS_PER_SIDE:
                causes.append(f"too_many_{side}_conditions:{len(conds)}")
                continue
            norm_conds: List[Dict[str, Any]] = []
            side_ok = True
            for i, cond in enumerate(conds):
                if not isinstance(cond, dict) or set(cond.keys()) != COND_KEYSET:
                    causes.append(f"bad_{side}_cond{i}_keys")
                    side_ok = False
                    continue
                feature = cond.get("feature")
                op = cond.get("op")
                value = cond.get("value")
                if feature not in feature_names:
                    causes.append(f"unknown_feature:{feature!r}")
                    side_ok = False
                if op not in OPERATORS:
                    causes.append(f"bad_op:{op!r}")
                    side_ok = False
                if not _is_num(value) or abs(float(value)) > MAX_THRESHOLD_ABS:
                    causes.append(f"bad_threshold:{value!r}")
                    side_ok = False
                if side_ok:
                    norm_conds.append({"feature": feature, "op": op,
                                       "value": float(value)})
            n_conditions_total += len(conds)
            if side_ok:
                sides_out[side] = {"logic": logic, "conditions": norm_conds}

    if n_conditions_total == 0:
        causes.append("no_conditions_any_side")

    if causes:
        return None, sorted(set(causes))
    spec = {
        "spec_version": SPEC_VERSION,
        "name": name.strip(),
        "coins": sorted(set(coins)),
        "cadence_minutes": int(cadence),
        "entries": {side: sides_out.get(side) for side in SIDES
                    if sides_out.get(side) is not None},
        "exit": {"sl_pct": float(sl_pct), "tp_pct": float(tp_pct),
                 "hold_hours": float(hold_hours)},
    }
    return spec, []


def eval_condition(feature_value: Optional[float], op: str, threshold: float) -> bool:
    """One numeric comparison. A missing feature is never true — conservative."""
    if feature_value is None:
        return False
    v = float(feature_value)
    if op == "gt":
        return v > threshold
    if op == "gte":
        return v >= threshold
    if op == "lt":
        return v < threshold
    if op == "lte":
        return v <= threshold
    if op == "abs_gte":
        return abs(v) >= threshold
    if op == "abs_lte":
        return abs(v) <= threshold
    return False  # unknown operator — validated away upstream, fail-closed anyway


def eval_side(side_block: Optional[Dict[str, Any]],
              features: Dict[str, Optional[float]]) -> bool:
    """True when one side's conditions fire. None block → False."""
    if not side_block:
        return False
    conds = side_block.get("conditions") or []
    results = [eval_condition(features.get(c["feature"]), c["op"], c["value"])
               for c in conds]
    if not results:
        return False
    if side_block.get("logic") == "any":
        return any(results)
    return all(results)  # default "all" — validation guarantees membership


def decide_direction(spec: Dict[str, Any],
                     features: Dict[str, Optional[float]]) -> Tuple[Optional[str], str]:
    """(direction, cause). long/short when exactly one side fires;
    both → conflict (no entry); neither → no_signal."""
    entries = spec.get("entries") or {}
    long_fire = eval_side(entries.get("long"), features)
    short_fire = eval_side(entries.get("short"), features)
    if long_fire and short_fire:
        return None, "conflict_both_sides"
    if long_fire:
        return "long", "entry"
    if short_fire:
        return "short", "entry"
    return None, "no_signal"


def diff_specs(old: Optional[Dict[str, Any]], new: Dict[str, Any]) -> Dict[str, Any]:
    """Compact structural diff for lf_agent_changes — enough to read what
    moved without storing two full documents (they are stored anyway, this
    is the human/dashboard view)."""
    out: Dict[str, Any] = {}
    if old is None:
        return {"initial": True, "name": new.get("name")}
    for key in sorted(SPEC_KEYSET - {"spec_version"}):
        before = old.get(key)
        after = new.get(key)
        if canonical_json(before if isinstance(before, dict) else {"v": before}) != \
           canonical_json(after if isinstance(after, dict) else {"v": after}):
            out[key] = {"from": before, "to": after}
    return out
