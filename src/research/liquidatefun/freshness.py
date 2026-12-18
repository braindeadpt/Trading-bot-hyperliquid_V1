"""Per-feed freshness evaluation for the Liquidate.Fun /v1/health payload.

Phase 1.1 (owner directive): ``meta.alerts`` empty is NOT proof of
freshness — the first probe showed the ``entry profiles`` feed 63 h late
(lag_s 226 493 vs allow_s 14 400) with zero alerts. The collector and the
models must evaluate freshness feed by feed, never by the alerts array.

The function is pure: no IO, no clock reading of its own — the caller
injects ``now`` (or it falls back to the payload's own ``meta.now`` so a
recorded payload evaluates exactly as it was when captured).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional


def _parse_time(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def feed_freshness(health_payload: Dict[str, Any],
                   now: Optional[datetime] = None) -> Dict[str, Dict[str, Any]]:
    """Evaluate every feed in a /v1/health payload.

    Returns ``{feed_name: {"age_s": float|None, "late": bool, "ok": bool}}``:

    - ``age_s`` — the feed's reported ``lag_s`` when present; otherwise the
      age derived from the feed's ``last`` timestamp against *now* (or the
      payload's ``meta.now``); ``None`` when neither is available.
    - ``late`` — the feed's own ``late`` flag OR ``lag_s`` beyond
      ``allow_s``, whichever catches it first. A feed missing both pieces
      of evidence is treated as late (conservative — absence of proof is
      not proof of freshness).
    - ``ok`` — ``not late``; the only boolean the collector/models should
      consult per feed.

    The real /v1/health emits ``feeds`` as a LIST of objects keyed by
    their ``feed`` name field (verified by the first probe,
    data/liquidatefun/probe/health.json)::

        [{"feed": "price", "last": "...", "lag_s": 0.8,
          "allow_s": 120, "late": false}, ...]

    A legacy dict-of-objects shape is also accepted. Missing or wrongly
    shaped ``feeds`` sections yield an empty mapping.
    """
    payload_now = _parse_time(
        (health_payload.get("meta") or {}).get("now")
        if isinstance(health_payload.get("meta"), dict) else None)
    reference = now or payload_now
    raw_feeds = health_payload.get("feeds")
    if isinstance(raw_feeds, dict):
        items = list(raw_feeds.items())
    elif isinstance(raw_feeds, list):
        items = [(str(f.get("feed")), f) for f in raw_feeds
                 if isinstance(f, dict) and f.get("feed")]
    else:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for name, feed in items:
        if not isinstance(feed, dict):
            out[name] = {"age_s": None, "late": True, "ok": False}
            continue
        lag = feed.get("lag_s")
        age_s: Optional[float] = float(lag) if isinstance(lag, (int, float)) else None
        if age_s is None:
            last = _parse_time(feed.get("last"))
            if last is not None and reference is not None:
                age_s = max(0.0, (reference - last).total_seconds())
        allow = feed.get("allow_s")
        reported_late = bool(feed.get("late", False))
        over_allowance = (
            age_s is not None
            and isinstance(allow, (int, float))
            and age_s > float(allow)
        )
        evidence_missing = age_s is None and feed.get("late") is None
        late = reported_late or over_allowance or evidence_missing
        out[name] = {"age_s": age_s, "late": late, "ok": not late}
    return out


def unhealthy_feeds(health_payload: Dict[str, Any],
                    now: Optional[datetime] = None) -> Dict[str, Dict[str, Any]]:
    """Only the feeds that fail freshness — the degraded-watchlist input."""
    return {name: state for name, state in feed_freshness(health_payload, now).items()
            if not state["ok"]}
