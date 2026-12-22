"""Marin LLM client — the frozen prereg's fixed M4/M5 provider (§7.7).

Contract (notes/liquidatefun-experiment-prereg-2026-11-27.md §7.7):

- OpenAI-compatible endpoint at ``https://fabric.marin.io/v1``; models are
  open weights on Marin-operated GPUs, Zero Data Retention by default.
- Fixed model ``deepseek-v4.1-flash-1214`` (dated version; 1 048 576 token
  context). M4 parameters fixed in the prereg: reasoning ON,
  ``temperature = 0``, ``max_tokens = 8 000`` (reasoning consumes the same
  budget — a low cap can exhaust itself thinking and answer nothing),
  strict ``json_schema`` output. Those are defaults here because Phases 5/6
  consume them; the probe uses smaller budgets.
- Key: ``MARIN_API_KEY`` (vault or env), never in code, logs or commits.
- 401/403 non-retry; 429/5xx and network failures retried with backoff,
  ``Retry-After`` respected.

The client is transport-only: cost caps (0.20 USD/day for M5, the 5 USD
balance alert) and the input-package freeze belong to the M4/M5 phases,
not to Phase 1. Stdlib-only at import time, same as ``client.py``.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .keyload import redact, resolve_api_key  # relative: works in-repo and in the bare-host probe copy

logger = logging.getLogger(__name__)

BASE_URL = "https://fabric.marin.io/v1"
KEY_ENV_NAME = "MARIN_API_KEY"
DEFAULT_MODEL = "deepseek-v4.1-flash-1214"
DEFAULT_TIMEOUT_S = 120.0  # reasoning models can think for a while
DEFAULT_MAX_RETRIES = 3
BACKOFF_BASE_S = 2.0
BACKOFF_CAP_S = 60.0
# Ceiling for server-supplied Retry-After: a hostile or broken server
# sending Retry-After: 86400 must not park the daemon for a day. The
# header is still respected — just never beyond this cap.
RETRY_AFTER_CAP_S = 120.0
RETRY_STATUSES = (429, 500, 502, 503, 504)

# Transport signature (POST): (url, headers, body, timeout_s) ->
# (status, headers, body). Injectable for fake-response tests.
PostTransport = Callable[[str, Dict[str, str], bytes, float],
                         Tuple[int, Dict[str, str], bytes]]


class MarinError(Exception):
    """Base class for all Marin client errors."""


class MarinKeyMissing(MarinError):
    """No MARIN_API_KEY in vault or environment — raised before any call."""


class MarinAuthError(MarinError):
    """401/403 — never retried."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class MarinUnavailable(MarinError):
    """Retries exhausted on 429/5xx or network failure."""


class MarinResponseError(MarinError):
    """200 with invalid JSON or without the contracted chat-completions shape."""


class MarinEmptyResponseError(MarinResponseError):
    """200 with a well-formed envelope but an assistant message carrying
    neither string content nor usable tool_calls — the 2026-12-21 failure
    mode. Carries response metadata (never secrets) so the research loop
    can persist WHAT the model actually returned before deciding to retry:
    finish_reason, token usage incl. reasoning tokens when the provider
    reports them, and whether tool_calls arrived malformed."""

    def __init__(self, message: str, *, finish_reason: Optional[str] = None,
                 usage: Optional[Dict[str, Any]] = None,
                 tool_calls_present: bool = False,
                 tool_calls_malformed: bool = False,
                 n_tool_calls: int = 0) -> None:
        super().__init__(message)
        self.finish_reason = finish_reason
        self.usage = usage or {}
        self.tool_calls_present = tool_calls_present
        self.tool_calls_malformed = tool_calls_malformed
        self.n_tool_calls = n_tool_calls

    @property
    def reasoning_tokens(self) -> Optional[int]:
        details = self.usage.get("completion_tokens_details")
        if isinstance(details, dict):
            val = details.get("reasoning_tokens")
            return int(val) if val is not None else None
        return None


def _urllib_post_transport(url: str, headers: Dict[str, str], body: bytes,
                           timeout: float) -> Tuple[int, Dict[str, str], bytes]:
    """Default POST transport over urllib."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")  # audit-ok: AUDIT-003 — frozen prereg's declared LLM host (fabric.marin.io, §7.7, allowlisted); OpenAI-compatible chat, key via env/vault only
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # audit-ok: AUDIT-003 — same justification
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read() or b""
        except Exception:  # unreadable error body — the status still matters
            err_body = b""
        hdrs = dict(exc.headers.items()) if exc.headers is not None else {}
        return exc.code, hdrs, err_body


@dataclass
class MarinResponse:
    """One validated chat-completion answer.

    ``content`` is the assistant message text (the JSON document when a
    strict response format was requested). ``reasoning`` is whatever the
    model exposed of its thinking (field name verified by the probe —
    candidates ``reasoning_content``/``reasoning``). ``usage`` carries the
    token counts the cost accounting of later phases depends on.
    """
    model: str
    content: str
    finish_reason: Optional[str]
    usage: Dict[str, Any] = field(default_factory=dict)
    reasoning: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)
    # M5 tool-calling: OpenAI-shape tool_calls of the assistant message,
    # each {"id", "type": "function", "function": {"name", "arguments"}}.
    # Empty when the answer is plain content.
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)


class MarinClient:
    """Synchronous OpenAI-compatible chat client for Marin.

    ``transport``/``sleep`` are injectable for fake-response tests.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        base_url: str = BASE_URL,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        transport: Optional[PostTransport] = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._key = api_key or resolve_api_key(KEY_ENV_NAME)
        self._base_url = base_url.rstrip("/")
        self._timeout = float(timeout_s)
        self._max_retries = int(max_retries)
        self._transport = transport or _urllib_post_transport
        self._sleep = sleep
        if not self._key:
            logger.error("%s missing in vault and environment — every call "
                         "will fail before any HTTP traffic", KEY_ENV_NAME)
        else:
            logger.info("MarinClient ready (key %s)", redact(self._key))

    def chat_completion(
        self,
        messages: List[Dict[str, Any]],
        *,
        model: str = DEFAULT_MODEL,
        temperature: float = 0.0,
        max_tokens: int = 8000,
        response_format: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> MarinResponse:
        """POST /chat/completions once (with retries on transient failures).

        The defaults are the prereg's fixed M4 parameters (§7.7). Callers
        that pass ``response_format`` get the raw text back — schema
        validation of the content belongs to the M4/M5 decision layer.
        ``tools`` is the OpenAI tool-calling schema list (M5 research loop);
        the endpoint replies with assistant ``tool_calls`` the caller then
        executes and feeds back as ``role: tool`` messages.
        """
        if not self._key:
            raise MarinKeyMissing(
                f"{KEY_ENV_NAME} not found in vault or environment — "
                "refusing to call Marin without a key")
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if response_format is not None:
            payload["response_format"] = response_format
        if tools is not None:
            payload["tools"] = tools
        if extra_body:
            payload.update(extra_body)
        url = f"{self._base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "hyperliquid-research-liquidatefun/phase1",
        }
        body = json.dumps(payload).encode("utf-8")
        status, _resp_headers, resp_body = self._call_with_retries(url, headers, body)
        return self._validate(status, resp_body)

    # -- internals -------------------------------------------------------------

    def _call_with_retries(self, url: str, headers: Dict[str, str],
                           body: bytes) -> Tuple[int, Dict[str, str], bytes]:
        last_error: Optional[Exception] = None
        for attempt in range(self._max_retries + 1):
            try:
                status, resp_headers, resp_body = self._transport(
                    url, headers, body, self._timeout)
            except Exception as exc:  # network failure — retriable
                last_error = exc
                logger.warning("marin chat network error (%s), attempt %d/%d",
                               type(exc).__name__, attempt + 1, self._max_retries + 1)
                if attempt < self._max_retries:
                    self._backoff(attempt, None)
                continue
            if status in RETRY_STATUSES:
                retry_after = _retry_after_seconds(resp_headers)
                logger.warning("marin chat HTTP %d, attempt %d/%d (Retry-After=%s)",
                               status, attempt + 1, self._max_retries + 1, retry_after)
                last_error = MarinUnavailable(f"chat/completions HTTP {status}")
                if attempt < self._max_retries:
                    self._backoff(attempt, retry_after)
                continue
            return status, resp_headers, resp_body
        raise MarinUnavailable(
            f"chat/completions failed after {self._max_retries + 1} attempts: "
            f"{last_error}")

    def _backoff(self, attempt: int, retry_after: Optional[float]) -> None:
        delay = min(BACKOFF_BASE_S * (2 ** attempt), BACKOFF_CAP_S)
        if retry_after is not None:
            delay = max(delay, retry_after)
        self._sleep(delay)

    def _validate(self, status: int, body: bytes) -> MarinResponse:
        if status in (401, 403):
            raise MarinAuthError(status, f"Marin auth/access failure ({status})")
        if status != 200:
            raise MarinResponseError(
                f"chat/completions unexpected HTTP {status}: {body[:200]!r}")
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise MarinResponseError("Marin returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise MarinResponseError("Marin payload is not a JSON object")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise MarinResponseError(
                "Marin payload lacks choices[] — not a chat-completions shape")
        message = choices[0].get("message") or {}
        content = message.get("content")
        raw_tool_calls = message.get("tool_calls")
        tool_calls = raw_tool_calls if isinstance(raw_tool_calls, list) else []
        malformed = raw_tool_calls is not None and (
            not isinstance(raw_tool_calls, list)
            or any(not isinstance(tc, dict) or "function" not in tc for tc in raw_tool_calls))
        if not isinstance(content, str):
            if tool_calls and not malformed:
                content = ""  # tool-calling turn: the answer IS the calls
            else:
                raise MarinEmptyResponseError(
                    "Marin assistant message has no string content",
                    finish_reason=choices[0].get("finish_reason"),
                    usage=payload.get("usage") or {},
                    tool_calls_present=raw_tool_calls is not None,
                    tool_calls_malformed=bool(malformed),
                    n_tool_calls=len(tool_calls))
        reasoning = message.get("reasoning_content") or message.get("reasoning")
        return MarinResponse(
            model=str(payload.get("model") or ""),
            content=content,
            finish_reason=choices[0].get("finish_reason"),
            usage=payload.get("usage") or {},
            reasoning=reasoning if isinstance(reasoning, str) else None,
            raw=payload,
            tool_calls=[tc for tc in tool_calls if isinstance(tc, dict)],
        )


def _retry_after_seconds(headers: Dict[str, str]) -> Optional[float]:
    for key, value in headers.items():
        if key.lower() == "retry-after":
            try:
                return min(float(value), RETRY_AFTER_CAP_S)
            except (TypeError, ValueError):
                return None
    return None
