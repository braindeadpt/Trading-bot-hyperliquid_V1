"""Liquidate.Fun data API client — Phase 1/1.1 of the frozen experiment prereg.

Contract (notes/liquidatefun-experiment-plan-2026-11-24.md §Fase 1,
notes/liquidatefun-experiment-prereg-2026-11-27.md §7.5/§7.6):

- GET-only bearer-key API at https://mcp.liquidate.fun. Times are UTC,
  sizes are USD. Every answer carries ``meta.as_of`` and ``meta.alerts``
  (non-empty alerts = a feed is late on their side).
- Explicit timeouts, retry with exponential backoff on 429/503/504,
  ``Retry-After`` respected. 401/403 are non-retry errors.
- Persistent per-UTC-day budget with per-consumer sub-caps in ONE state
  file (frozen prereg §7.5/§7.6): ``collect`` = 850/day, ``m5`` = 150/day,
  combined total 1 000/day never exceeded. Exhausting one consumer never
  blocks the other. Every client declares its consumer; an unknown consumer
  is an error before any HTTP traffic.
- The read→check→increment→write cycle runs under an exclusive inter-process
  file lock (the recorder and M5 will be separate processes). Lock timeout
  ~5 s refuses the call — a call never goes out uncounted.
- Corrupted counter reconstruction (owner decision, Phase 1.1): every call
  is also appended to ``calls-YYYY-MM-DD.jsonl`` before the HTTP traffic.
  If the counter JSON is unreadable the day's counters are rebuilt from
  that journal plus a +5 %-of-cap safety margin per consumer; if the
  journal is lost too, the day is assumed exhausted (fail-closed,
  ``budget_state_lost``) — the budget never restarts from zero.
- Key resolution: vault first, env ``LIQUIDATEFUN_API_KEY`` as fallback;
  absent -> clear error before any HTTP call. The key is never logged.

The module is stdlib-only at import time so the probe can run from a bare
host checkout (the package gets copied next to the probe script).
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .keyload import redact, resolve_api_key  # relative: works in-repo and in the bare-host probe copy

logger = logging.getLogger(__name__)

BASE_URL = "https://mcp.liquidate.fun"
KEY_ENV_NAME = "LIQUIDATEFUN_API_KEY"
# Reference copy of the public OpenAPI description saved at Phase 1 boot
# (plan §2): data/liquidatefun/openapi-1.35.json. Responses recorded by the
# probe tag this version so later schema drift is visible.
OPENAPI_REFERENCE_VERSION = "1.35"
DEFAULT_TIMEOUT_S = 20.0
DEFAULT_MAX_RETRIES = 3
BACKOFF_BASE_S = 2.0
BACKOFF_CAP_S = 60.0
# Ceiling for server-supplied Retry-After: a hostile or broken server
# sending Retry-After: 86400 must not park the daemon for a day. The
# header is still respected — just never beyond this cap.
RETRY_AFTER_CAP_S = 120.0
# Frozen prereg §7.5/§7.6 — per-consumer sub-caps in one shared state file.
# collect 850/day (recolha) + m5 150/day (M5 exploration) + m6 500/day
# (M6 context, owner decision 2026-12-23 — prereg note) = the bot's combined
# 1 500/day of the key's 2 000/day 30-day plan; the remaining 500/day is
# the CLAREZA project's margin (owner decision 2026-12-23), untouchable
# from here.
CONSUMER_CAPS: Dict[str, int] = {"collect": 850, "m5": 150, "m6": 500}
TOTAL_CAP = sum(CONSUMER_CAPS.values())  # 1 500 — never exceeded
LOCK_TIMEOUT_S = 5.0
LOCK_RETRY_S = 0.05
RECONSTRUCTION_MARGIN_PCT = 0.05  # +5 % of each consumer cap on rebuild
RETRY_STATUSES = (429, 503, 504)
DEFAULT_BUDGET_PATH = Path("data/liquidatefun/api_budget.json")

# Transport signature: (url, headers, timeout_s) -> (status, headers, body).
# Injectable so tests can script fake responses without any network.
Transport = Callable[[str, Dict[str, str], float], Tuple[int, Dict[str, str], bytes]]


class LiquidateFunError(Exception):
    """Base class for all client errors."""


class LiquidateFunKeyMissing(LiquidateFunError):
    """No API key in vault or environment — raised before any HTTP call."""


class LiquidateFunUnknownConsumer(LiquidateFunError):
    """Consumer not in the prereg's cap table — raised before any HTTP call."""


class LiquidateFunAuthError(LiquidateFunError):
    """401 (invalid key) or 403 (access expired) — never retried."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class LiquidateFunBudgetExhausted(LiquidateFunError):
    """The call was never made. ``cause`` is machine-readable:
    ``cap_reached`` (consumer or total cap), ``budget_lock_timeout``
    (could not take the inter-process lock in time) or
    ``budget_state_lost`` (counter corrupted AND journal missing — the
    fail-closed day-exhausted assumption)."""

    def __init__(self, message: str, *, cause: str = "cap_reached") -> None:
        super().__init__(message)
        self.cause = cause


class LiquidateFunUnavailable(LiquidateFunError):
    """Retries exhausted on 429/503/504 or network failure."""


class LiquidateFunResponseError(LiquidateFunError):
    """200 with invalid JSON, or missing/unparseable ``meta.as_of``."""


def _urllib_transport(url: str, headers: Dict[str, str],
                      timeout: float) -> Tuple[int, Dict[str, str], bytes]:
    """Default transport over urllib. GET only; the URL path is built from
    module constants plus validated parameters, never caller-controlled
    free text.
    """
    req = urllib.request.Request(url, headers=headers)  # audit-ok: AUDIT-003 — frozen prereg's declared data host (mcp.liquidate.fun, allowlisted); GET-only public market data, key via env/vault never settings.yaml
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # audit-ok: AUDIT-003 — same justification
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read() or b""
        except Exception:  # unreadable error body — the status still matters
            body = b""
        hdrs = dict(exc.headers.items()) if exc.headers is not None else {}
        return exc.code, hdrs, body


def _parse_as_of(raw: Any) -> datetime:
    """Parse ``meta.as_of`` into an aware UTC datetime.

    The public OpenAPI description only documents 'times are UTC'; accept
    ISO 8601 strings (with or without 'Z') and numeric epoch seconds/ms so
    the validator matches whatever the live API actually emits.
    """
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        value = float(raw)
        if value > 1e12:  # epoch milliseconds
            value = value / 1000.0
        return datetime.fromtimestamp(value, tz=timezone.utc)
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise LiquidateFunResponseError(
                f"meta.as_of is not parseable: {raw!r}") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    raise LiquidateFunResponseError(f"meta.as_of missing or invalid: {raw!r}")


@dataclass
class LfResponse:
    """One validated API answer.

    ``payload`` is the full decoded body; ``as_of``/``alerts`` are the
    contracted freshness metadata every answer carries (plan §2). They are
    exposed separately because the recorder and the models must persist and
    act on them.
    """
    endpoint: str
    status: int
    payload: Dict[str, Any]
    as_of: datetime
    alerts: List[Any] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Cross-platform inter-process file lock
# ---------------------------------------------------------------------------

def _lock_fd_nonblocking(fd: int) -> bool:
    """Try an exclusive byte-0 lock once. True when acquired."""
    if sys.platform == "win32":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    else:
        import fcntl
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


class _FileLock:
    """Exclusive inter-process lock on a side-car lock file.

    Polls the non-blocking primitive until *timeout_s*; on timeout raises
    LiquidateFunBudgetExhausted(cause="budget_lock_timeout") — the caller
    must never proceed uncounted.
    """

    def __init__(self, path: Path, timeout_s: float = LOCK_TIMEOUT_S) -> None:
        self._path = Path(path)
        self._timeout = float(timeout_s)
        self._fd: Optional[int] = None

    def __enter__(self) -> "_FileLock":
        self._path.parent.mkdir(parents=True, exist_ok=True)  # audit-ok: AUDIT-004 — in-project budget lock side-car, same justification as the budget state file
        fd = os.open(str(self._path), os.O_RDWR | os.O_CREAT, 0o644)
        deadline = time.monotonic() + self._timeout
        while True:
            if _lock_fd_nonblocking(fd):
                self._fd = fd
                return self
            if time.monotonic() >= deadline:
                os.close(fd)
                raise LiquidateFunBudgetExhausted(
                    f"budget lock {self._path} not acquired within "
                    f"{self._timeout}s — refusing the call uncounted",
                    cause="budget_lock_timeout")
            time.sleep(LOCK_RETRY_S)

    def __exit__(self, *exc_info: Any) -> None:
        if self._fd is not None:
            _unlock_fd(self._fd)
            os.close(self._fd)
            self._fd = None


# ---------------------------------------------------------------------------
# Persistent budget with sub-caps, locking and conservative reconstruction
# ---------------------------------------------------------------------------

class _DailyBudget:
    """Persistent per-UTC-day budget with per-consumer sub-caps (§7.5/§7.6).

    State file shape::

        {"date": "YYYY-MM-DD", "total": N,
         "by_consumer": {"collect": x, "m5": y},
         "endpoints": {"/v1/snapshot": z, ...},
         "reconstructed": {...}}   # only after a corruption rebuild

    ``spend()`` runs BEFORE every HTTP request, entirely inside the
    inter-process lock: load (with rollover/reconstruction), refuse when
    the consumer's cap or the total cap is reached, otherwise increment,
    persist atomically and append the journal line. Overcounting on a
    crash is deliberate — the conservative direction. Every request counts,
    including retries and failures, because the server-side quota sees
    them too.
    """

    def __init__(self, path: Path, caps: Optional[Dict[str, int]] = None,
                 lock_timeout_s: float = LOCK_TIMEOUT_S) -> None:
        self._path = Path(path)
        self._caps = dict(caps) if caps else dict(CONSUMER_CAPS)
        self._total_cap = sum(self._caps.values())
        self._lock_timeout = float(lock_timeout_s)

    # -- paths ---------------------------------------------------------------

    @property
    def lock_path(self) -> Path:
        return self._path.with_suffix(".lock")

    def journal_path(self, day: str) -> Path:
        return self._path.parent / f"calls-{day}.jsonl"

    # -- public ----------------------------------------------------------------

    def caps(self) -> Dict[str, int]:
        return dict(self._caps)

    def spend(self, consumer: str, endpoint: str) -> int:
        """Reserve one call for *consumer*; returns that consumer's count.

        Raises LiquidateFunBudgetExhausted before any HTTP traffic when the
        consumer cap or the combined total is reached, when the lock times
        out, or when the state is unrecoverably lost.
        """
        if consumer not in self._caps:
            raise LiquidateFunUnknownConsumer(
                f"unknown Liquidate.Fun consumer {consumer!r} — the prereg's "
                f"cap table is {sorted(self._caps)}; refusing before any HTTP")
        with _FileLock(self.lock_path, self._lock_timeout):
            state = self._load_locked()
            cap = self._caps[consumer]
            count = state["by_consumer"].get(consumer, 0)
            if count >= cap or state["total"] >= self._total_cap:
                raise LiquidateFunBudgetExhausted(
                    f"Liquidate.Fun budget exhausted for {consumer!r} "
                    f"({count}/{cap} consumer, {state['total']}/{self._total_cap} "
                    f"total on {state['date']} UTC) — the cycle must be "
                    f"recorded as not_decided (prereg §7.6)",
                    cause="cap_reached")
            state["by_consumer"][consumer] = count + 1
            state["total"] += 1
            endpoints = state.setdefault("endpoints", {})
            endpoints[endpoint] = endpoints.get(endpoint, 0) + 1
            self._save_locked(state)
            self._append_journal_locked(state["date"], consumer, endpoint)
            return state["by_consumer"][consumer]

    def calls_today(self) -> Dict[str, Any]:
        """{date, total, by_consumer} for diagnostics — lock-protected read."""
        with _FileLock(self.lock_path, self._lock_timeout):
            state = self._load_locked()
            # normalize absent consumers to 0: a state file written before a
            # consumer existed (e.g. pre-m6) reads as zero, never as missing
            by_consumer = {name: int(state["by_consumer"].get(name, 0))
                           for name in self._caps}
            return {"date": state["date"], "total": state["total"],
                    "by_consumer": by_consumer}

    # -- internals under the lock ----------------------------------------------

    def _today(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _fresh_state(self, day: str) -> Dict[str, Any]:
        return {"date": day, "total": 0,
                "by_consumer": {name: 0 for name in self._caps},
                "endpoints": {}}

    def _valid_shape(self, state: Any, day: str) -> bool:
        if not isinstance(state, dict) or state.get("date") != day:
            return False
        if not isinstance(state.get("total"), int):
            return False
        if not isinstance(state.get("by_consumer"), dict):
            return False
        return all(isinstance(v, int)
                   for v in state["by_consumer"].values())

    def _load_locked(self) -> Dict[str, Any]:
        day = self._today()
        try:
            state = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self._fresh_state(day)
        except Exception:
            state = None  # unreadable JSON — corruption path below
        if state is not None:
            if self._valid_shape(state, day):
                return state
            if isinstance(state, dict) and state.get("date") != day:
                return self._fresh_state(day)  # legitimate day rollover
        # Corrupted same-day state — conservative reconstruction (owner
        # decision, Phase 1.1): rebuild from the journal, never from zero.
        return self._reconstruct_locked(day)

    def _reconstruct_locked(self, day: str) -> Dict[str, Any]:
        journal = self.journal_path(day)
        counts: Dict[str, int] = {name: 0 for name in self._caps}
        endpoints: Dict[str, int] = {}
        journal_ok = False
        try:
            with journal.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue  # skip torn trailing lines, count the rest
                    consumer = row.get("consumer")
                    if consumer in counts:
                        counts[consumer] += 1
                        journal_ok = True
                    endpoint = row.get("endpoint")
                    if isinstance(endpoint, str):
                        endpoints[endpoint] = endpoints.get(endpoint, 0) + 1
        except Exception:
            journal_ok = False
        if not journal_ok and not journal.exists():
            journal_ok = False
        if not journal_ok:
            # Counter corrupted AND journal missing/useless — fail-closed:
            # assume the day is exhausted, never restart from zero.
            logger.error("liquidate.fun budget state lost for %s (counter "
                         "corrupted AND journal missing) — assuming the day "
                         "is exhausted; cycles become not_decided", day)
            raise LiquidateFunBudgetExhausted(
                f"budget state lost for {day} — counter corrupted and "
                f"journal missing; assuming exhausted (fail-closed)",
                cause="budget_state_lost")
        # Rebuild plus the +5 %-of-cap safety margin per consumer — the
        # journal may be missing appends that never got flushed.
        state = self._fresh_state(day)
        for name, count in counts.items():
            margin = int(self._caps[name] * RECONSTRUCTION_MARGIN_PCT + 0.999)
            state["by_consumer"][name] = count + margin
        state["total"] = sum(state["by_consumer"].values())
        state["endpoints"] = endpoints
        state["reconstructed"] = {
            "at": datetime.now(timezone.utc).isoformat(),
            "margin_pct": RECONSTRUCTION_MARGIN_PCT,
            "journal_counts": counts,
            "reason": "counter file corrupted; rebuilt from journal + margin",
        }
        logger.warning("liquidate.fun budget counter for %s RECONSTRUCTED "
                       "from journal: %s (+5%% margin per consumer) — "
                       "dashboard event required", day, counts)
        self._save_locked(state)
        return state

    def _save_locked(self, state: Dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        # write + fsync the file, atomic replace, then fsync the directory —
        # without both fsyncs a power loss can still lose the rename even
        # though tmp+replace is atomic at the VFS level.
        with tmp.open("w", encoding="utf-8") as fh:  # audit-ok: AUDIT-004 — in-project relative budget state file (data/liquidatefun/), atomic tmp+replace+fsync, required by frozen prereg §7.6
            fh.write(json.dumps(state, indent=1))
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(self._path)
        try:
            dir_fd = os.open(str(self._path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass  # directory fsync unsupported on some platforms — file fsync stands

    def _append_journal_locked(self, day: str, consumer: str, endpoint: str) -> None:
        journal = self.journal_path(day)
        row = {"ts": datetime.now(timezone.utc).isoformat(),
               "consumer": consumer, "endpoint": endpoint}
        try:
            with journal.open("a", encoding="utf-8") as fh:  # audit-ok: AUDIT-004 — in-project append-only call journal, the corruption-recovery evidence required by the owner's Phase 1.1 directive
                fh.write(json.dumps(row) + "\n")
        except Exception as exc:
            # The counted spend already happened — losing the journal line
            # only weakens a future reconstruction, never today's accounting.
            logger.warning("budget journal append failed (%s) — continuing",
                           type(exc).__name__)


class LiquidateFunClient:
    """Synchronous Liquidate.Fun GET client.

    ``consumer`` is mandatory and must exist in the prereg's cap table
    (``collect`` | ``m5`` | ``m6``) — an unknown consumer is an error before any
    HTTP traffic. Parameters are injectable for tests: ``transport``
    scripts fake responses, ``sleep`` records backoff instead of waiting,
    ``budget_path`` points at a tmp file.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        consumer: str,
        base_url: str = BASE_URL,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        budget_path: Optional[Path] = None,
        budget_caps: Optional[Dict[str, int]] = None,
        transport: Optional[Transport] = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if consumer not in (budget_caps or CONSUMER_CAPS):
            raise LiquidateFunUnknownConsumer(
                f"unknown Liquidate.Fun consumer {consumer!r} — the prereg's "
                f"cap table is {sorted(budget_caps or CONSUMER_CAPS)}; "
                "refusing before any HTTP")
        self.consumer = consumer
        self._key = api_key or resolve_api_key(KEY_ENV_NAME)
        self._base_url = base_url.rstrip("/")
        self._timeout = float(timeout_s)
        self._max_retries = int(max_retries)
        self._transport = transport or _urllib_transport
        self._sleep = sleep
        self._budget = _DailyBudget(
            Path(budget_path) if budget_path else DEFAULT_BUDGET_PATH,
            caps=budget_caps)
        if not self._key:
            logger.error("%s missing in vault and environment — every call "
                         "will fail before any HTTP traffic", KEY_ENV_NAME)
        else:
            logger.info("LiquidateFunClient ready (key %s, consumer %s)",
                        redact(self._key), consumer)

    # -- public endpoints ----------------------------------------------------

    def health(self, format: str = "json") -> LfResponse:
        """GET /v1/health — per-feed freshness and live coins (plan §2)."""
        return self._get("/v1/health", {"format": format})

    def snapshot(self, coin: str, format: str = "json") -> LfResponse:
        """GET /v1/snapshot?coin= — the one-coin right-now bundle."""
        return self._get("/v1/snapshot", {"coin": coin, "format": format})

    def hl_orders(self, coin: str, pct_band: float = 1.0,
                  format: str = "json") -> LfResponse:
        """GET /v1/hl_orders — resting HL stops/TPs/limits binned at 0.1%."""
        return self._get("/v1/hl_orders", {
            "coin": coin, "pct_band": str(pct_band), "format": format})

    def carry(self, coin: str, format: str = "json") -> LfResponse:
        """GET /v1/carry — funding across exchanges on one 8h scale."""
        return self._get("/v1/carry", {"coin": coin, "format": format})

    # -- M6 v2 endpoints (owner decision 2026-12-23) --------------------------
    # Thin wrappers over the documented parameters — the M6 context collector
    # owns the extraction of useful fields, the client only transports.

    def news(self, coin: str = "", hours: int = 24, limit: int = 50,
             format: str = "json") -> LfResponse:
        """GET /v1/news — headlines newest first, each with its site times."""
        return self._get("/v1/news", {
            "coin": coin, "hours": str(hours), "limit": str(limit),
            "format": format})

    def catalysts(self, only: str = "all", days_back: int = 7,
                  days_ahead: int = 7, country: str = "USA",
                  importance: str = "high",
                  format: str = "json") -> LfResponse:
        """GET /v1/catalysts — scheduled releases with forecast/previous/actual."""
        return self._get("/v1/catalysts", {
            "only": only, "days_back": str(days_back),
            "days_ahead": str(days_ahead), "country": country,
            "importance": importance, "format": format})

    def context(self, coin: str = "BTC", format: str = "json") -> LfResponse:
        """GET /v1/context — how unusual the coin's readings are vs history."""
        return self._get("/v1/context", {"coin": coin, "format": format})

    def flow(self, coin: str = "BTC", minutes: int = 60, bucket: int = 5,
             format: str = "json") -> LfResponse:
        """GET /v1/flow — taker flow and maker behaviour per time bucket."""
        return self._get("/v1/flow", {
            "coin": coin, "minutes": str(minutes), "bucket": str(bucket),
            "format": format})

    def hl_stops(self, coin: str = "BTC", minutes: int = 60, limit: int = 12,
                 wallets: str = "no", format: str = "json") -> LfResponse:
        """GET /v1/hl_stops — the stops/take-profits that fired on Hyperliquid."""
        return self._get("/v1/hl_stops", {
            "coin": coin, "minutes": str(minutes), "limit": str(limit),
            "wallets": wallets, "format": format})

    def calls_today(self) -> Dict[str, Any]:
        """{date, total, by_consumer} — diagnostics for the report."""
        return self._budget.calls_today()

    # -- internals -------------------------------------------------------------

    def _get(self, path: str, params: Dict[str, str]) -> LfResponse:
        if not self._key:
            raise LiquidateFunKeyMissing(
                f"{KEY_ENV_NAME} not found in vault or environment — "
                f"refusing to call {path} without a key")
        query = urllib.parse.urlencode({k: v for k, v in params.items()
                                        if v not in (None, "")})
        url = f"{self._base_url}{path}?{query}" if query else f"{self._base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._key}",
            "User-Agent": "hyperliquid-research-liquidatefun/phase1",
            "Accept": "application/json",
        }
        status, resp_headers, body = self._call_with_retries(path, url, headers)
        return self._validate(path, status, resp_headers, body)

    def _call_with_retries(self, path: str, url: str,
                           headers: Dict[str, str]) -> Tuple[int, Dict[str, str], bytes]:
        last_error: Optional[Exception] = None
        for attempt in range(self._max_retries + 1):
            self._budget.spend(self.consumer, path)  # before any traffic — never after
            try:
                status, resp_headers, body = self._transport(url, headers, self._timeout)
            except LiquidateFunError:
                raise
            except Exception as exc:  # network failure — retriable
                last_error = exc
                logger.warning("liquidate.fun %s network error (%s), attempt %d/%d",
                               path, type(exc).__name__, attempt + 1, self._max_retries + 1)
                if attempt < self._max_retries:
                    self._backoff(attempt, None)
                continue
            if status in RETRY_STATUSES:
                retry_after = _retry_after_seconds(resp_headers)
                logger.warning("liquidate.fun %s HTTP %d, attempt %d/%d (Retry-After=%s)",
                               path, status, attempt + 1, self._max_retries + 1, retry_after)
                last_error = LiquidateFunUnavailable(f"{path} HTTP {status}")
                if attempt < self._max_retries:
                    self._backoff(attempt, retry_after)
                continue
            return status, resp_headers, body
        raise LiquidateFunUnavailable(
            f"{path} failed after {self._max_retries + 1} attempts: {last_error}")

    def _backoff(self, attempt: int, retry_after: Optional[float]) -> None:
        delay = min(BACKOFF_BASE_S * (2 ** attempt), BACKOFF_CAP_S)
        if retry_after is not None:
            delay = max(delay, retry_after)
        self._sleep(delay)

    def _validate(self, path: str, status: int,
                  resp_headers: Dict[str, str], body: bytes) -> LfResponse:
        if status == 401:
            raise LiquidateFunAuthError(401, "chave inválida (401) — Liquidate.Fun")
        if status == 403:
            raise LiquidateFunAuthError(403, "acesso expirado (403) — Liquidate.Fun")
        if status != 200:
            raise LiquidateFunResponseError(
                f"{path} unexpected HTTP {status}: {body[:200]!r}")
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise LiquidateFunResponseError(
                f"{path} returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise LiquidateFunResponseError(
                f"{path} payload is not a JSON object")
        meta = payload.get("meta")
        if not isinstance(meta, dict) or "as_of" not in meta:
            raise LiquidateFunResponseError(
                f"{path} payload lacks the contracted meta.as_of (plan §2)")
        as_of = _parse_as_of(meta.get("as_of"))
        alerts = meta.get("alerts")
        if not isinstance(alerts, list):
            alerts = [alerts] if alerts else []
        if alerts:
            logger.warning("liquidate.fun %s meta.alerts non-empty: %s "
                           "(degraded feed — models must not decide on it)",
                           path, alerts)
        return LfResponse(endpoint=path, status=status, payload=payload,
                          as_of=as_of, alerts=alerts)


def _retry_after_seconds(headers: Dict[str, str]) -> Optional[float]:
    for key, value in headers.items():
        if key.lower() == "retry-after":
            try:
                return min(float(value), RETRY_AFTER_CAP_S)
            except (TypeError, ValueError):
                return None
    return None
