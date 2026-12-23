"""Hyperliquid ``allMids`` public REST fetch — the mid HL source for
paper entries/marks (frozen prereg §2/§3).

- POST ``https://api.hyperliquid.xyz/info`` ``{"type": "allMids"}`` — public,
  no key, does NOT count against the Liquidate.Fun budget.
- The frozen prereg requires the recorder to capture the mid at every 5-min
  decision cycle; entries/marks NEVER use the aggregated /v1/snapshot price.
- ``api.hyperliquid.xyz`` is already in the AUDIT-003 allowlist (line 196).

Pure fetch + parse, no state — the recorder owns persistence and cadence.
"""
from __future__ import annotations

import json
import logging
import urllib.request
from typing import Dict, Optional

logger = logging.getLogger(__name__)

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
ALLMIDS_BODY = json.dumps({"type": "allMids"}).encode("utf-8")
DEFAULT_TIMEOUT_S = 10.0


class HlMidsError(Exception):
    """Network/parse failure — the caller records a failed cycle row."""


def post_info(body: Dict[str, object], timeout_s: float = DEFAULT_TIMEOUT_S,
              opener=None) -> tuple[object, int]:
    """One public ``/info`` POST. Returns ``(payload, wire_bytes)``.

    The request type is constructed inside process memory by trusted callers;
    the URL is a module constant and the endpoint needs no key. Raises
    HlMidsError on any transport/parse failure — never returns partial or
    invented data. ``opener`` is injectable for tests.
    """
    raw_body = json.dumps(body, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(  # audit-ok: AUDIT-003 — api.hyperliquid.xyz allowlisted (audit.py); fixed module constant, public endpoint, never caller-controlled
        HL_INFO_URL, data=raw_body,
        headers={"Content-Type": "application/json"}, method="POST")
    open_fn = opener or urllib.request.urlopen  # audit-ok: AUDIT-003 — api.hyperliquid.xyz is allowlisted (audit.py:196); fixed module constant, never caller-controlled
    try:
        with open_fn(req, timeout=timeout_s) as resp:
            raw = resp.read()
    except HlMidsError:
        raise
    except Exception as exc:
        raise HlMidsError(f"transport: {type(exc).__name__}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise HlMidsError(f"json: {type(exc).__name__}") from exc
    return payload, len(raw)


def fetch_all_mids(timeout_s: float = DEFAULT_TIMEOUT_S,
                   opener=None) -> Dict[str, float]:
    """One allMids POST. Returns ``{coin: mid}`` as floats."""
    payload, _wire_bytes = post_info({"type": "allMids"}, timeout_s, opener)
    if not isinstance(payload, dict):
        raise HlMidsError("payload not a dict")
    out: Dict[str, float] = {}
    for coin, value in payload.items():
        try:
            out[str(coin)] = float(value)
        except (TypeError, ValueError):
            continue  # non-numeric entries are skipped, not invented
    if not out:
        raise HlMidsError("no numeric mids in payload")
    return out


def extract_coins(mids: Dict[str, float], coins) -> Dict[str, Optional[float]]:
    """Project the payload onto the experiment universe — a missing coin
    is None (degraded row), never zero."""
    return {coin: mids.get(coin) for coin in coins}
