"""M6 fixed output schema, validation and versioned Marin parameters.

The agent proposes one action per coin. Validation is deliberately
state-aware: impossible actions are coerced to the safe state action and the
coercion is archived as a cause. The deterministic executor, never the model,
owns SL/TP/hold and order size.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..agent_input import canonical_json, sha256_text
from ..marin_client import DEFAULT_MODEL
from ..models import COINS

INPUT_VERSION = "lf_m6_input_v3"
DEFAULT_PROMPT_PATH = Path("prompts/lf_agent_m6_v2.md")

FIXED_PARAMS: Dict[str, Any] = {
    "temperature": 0.0,
    "max_tokens": 16000,
    "timeout_s": 60.0,
    "reasoning": "on",
    "transport_retries": 0,
}
RETRY_PARAMS: Dict[str, Any] = {
    "max_tokens": 4000,
    "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
}

_SYMBOL_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "action": {"type": "string", "enum": ["wait", "long", "short", "hold", "close"]},
        "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "reason": {"type": "string", "minLength": 1},
        "watching_for": {"type": "string", "maxLength": 200},
        "invalidation": {"type": "string", "maxLength": 200},
    },
    "required": ["action", "confidence", "reason", "watching_for", "invalidation"],
}

RESPONSE_FORMAT: Dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "lf_m6_decisions_v1",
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
FIXED_PARAMS["response_format"] = RESPONSE_FORMAT
FIXED_PARAMS["response_format_sha256"] = sha256_text(canonical_json(RESPONSE_FORMAT))

# The deterministic §4-§7 rules that alter behavior. They are part of the
# version hash exactly like the prompt/schema.
RULES_VERSION: Dict[str, Any] = {
    "detector": {
        "lookback_hours": 24, "min_history_hours": 6,
        "price_percentile": 99.9, "other_percentile": 99.0,
        "multi_trigger_min_metrics": 2,
    },
    "event": {"cooldown_minutes": 5, "max_calls_per_day": 96,
               "cooldown_reference": "called_or_queued_only",
               "queued_never_suppressed_by_later_event": True},
    "entries": {"max_per_coin_day": 8, "close_cooldown_minutes": 15,
                 "open_min_confidence": 0.6},
    "execution": {"notional_usd": 1000.0, "sl_pct": 1.0, "tp_pct": 3.0,
                   "hold_hours": 8.0, "slippage_pct": 0.020,
                   "taker_fee_pct": 0.045, "decision_late_ms": 90_000,
                   "agent_close": "deterministic_exit_scan_precedes"},
    "memory": {"decisions": 6, "trades": 5, "note_chars": 200,
                "note_overflow": "truncate_and_register",
                "last_decisions_carry_execution": True},
    "cost": {"daily_cap_usd": 0.50},
    # spec Emenda 2 (owner decision 2026-12-23): LF context in the package
    "lf_context": {"news_period_minutes": 15, "hourly_period_minutes": 60,
                   "event_fetch": "flow+hl_stops parallel, 5s total, missing with cause",
                   "stale_minutes": {"news": 30, "catalysts": 120, "context": 120},
                   "token_cap": 4000, "trim_order": "oldest_news_first",
                   "title_max_chars": 160, "titles_are_data": True},
}


def load_prompt(path: Path = DEFAULT_PROMPT_PATH) -> str:
    return Path(path).read_text(encoding="utf-8")


def compute_m6_agent_version(prompt_text: str,
                             model: str = DEFAULT_MODEL,
                             params: Optional[Dict[str, Any]] = None) -> str:
    material = {
        "provider": "marin",
        "model": model,
        "params": params or FIXED_PARAMS,
        "prompt_sha256": sha256_text(prompt_text),
        "input_version": INPUT_VERSION,
        "rules": RULES_VERSION,
    }
    return sha256_text(canonical_json(material))


def _fallback_action(has_position: bool) -> str:
    return "hold" if has_position else "wait"


def validate_m6_output(content: str,
                       positions: Dict[str, Optional[Dict[str, Any]]]
                       ) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """Validate one strict JSON answer against schema and current state.

    Returns ``(final_actions, causes)``. Any malformed item is coerced to the
    safe state action; the model's original action/reason are retained in the
    item for audit. A close is confidence-independent by design.
    """
    causes: List[str] = []
    doc: Any = None
    try:
        doc = json.loads(content)
    except Exception:
        causes.append("malformed_json")
    decisions = doc.get("decisions") if isinstance(doc, dict) else None
    if not isinstance(decisions, dict):
        causes.append("missing_decisions")
        decisions = {}
    final: Dict[str, Dict[str, Any]] = {}
    required_keys = {"action", "confidence", "reason", "watching_for", "invalidation"}
    for coin in COINS:
        pos = positions.get(coin)
        has_position = pos is not None
        item = decisions.get(coin)
        coin_causes: List[str] = []
        model_action: Optional[str] = None
        conf: Optional[float] = None
        reason = ""
        watching = ""
        invalidation = ""
        if not isinstance(item, dict):
            coin_causes.append("missing_coin_decision")
        else:
            if set(item.keys()) != required_keys:
                coin_causes.append("schema_keys")
            model_action = item.get("action") if isinstance(item.get("action"), str) else None
            if model_action not in ("wait", "long", "short", "hold", "close"):
                coin_causes.append("invalid_action")
            raw_conf = item.get("confidence")
            if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)) \
                    or not math.isfinite(float(raw_conf)) or not 0.0 <= float(raw_conf) <= 1.0:
                coin_causes.append("invalid_confidence")
            else:
                conf = float(raw_conf)
            for key, dest in (("reason", "reason"), ("watching_for", "watching"),
                              ("invalidation", "invalidation")):
                value = item.get(key)
                if not isinstance(value, str) or (key == "reason" and not value.strip()):
                    coin_causes.append(f"invalid_{key}")
                else:
                    # overlong notes are truncated at the schema limit and the
                    # truncation is archived — they never invalidate the action
                    if key in ("watching_for", "invalidation") and len(value) > 200:
                        coin_causes.append(f"{key}_truncated")
                        value = value[:200]
                    if dest == "reason":
                        reason = value.strip()
                    elif dest == "watching":
                        watching = value
                    else:
                        invalidation = value
        action = _fallback_action(has_position)
        blocking = [c for c in coin_causes if not c.endswith("_truncated")]
        if not blocking and model_action is not None:
            if has_position:
                if model_action in ("hold", "close"):
                    action = model_action
                else:
                    action = "hold"
                    coin_causes.append("invalid_action_for_state")
            else:
                if model_action in ("wait", "long", "short"):
                    action = model_action
                else:
                    action = "wait"
                    coin_causes.append("invalid_action_for_state")
            if action in ("long", "short") and conf is not None and conf < 0.6:
                action = "wait"
                coin_causes.append("low_confidence")
        causes.extend(f"{coin}:{c}" for c in coin_causes)
        final[coin] = {
            "action": action,
            "model_action": model_action,
            "confidence": conf,
            "reason": reason,
            "watching_for": watching,
            "invalidation": invalidation,
            "validation_causes": coin_causes,
        }
    return final, causes
