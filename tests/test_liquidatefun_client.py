"""Liquidate.Fun + Marin client tests — Phase 1/1.1, no network.

Fake responses are built from the public OpenAPI description (v1.35 copy in
data/liquidatefun/openapi-1.35.json): the documented contract is bearer
auth, GET-only, UTC times, ``meta.as_of`` + ``meta.alerts`` on every answer,
and the status vocabulary 200/400/401/403/429/503/504.

Phase 1.1 additions (owner directive): per-consumer sub-caps in one state
file (collect 850 / m5 150 / total 1 000), inter-process locking proven by
a real multiprocessing race to the cap, conservative corruption recovery
(counter corrupted / journal missing / both lost), and feed-by-feed
freshness evaluated against the REAL health.json captured by the first
probe — empty ``meta.alerts`` is not proof of freshness.
"""
from __future__ import annotations

import json
import multiprocessing
import urllib.error
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from src.research.liquidatefun.client import (
    CONSUMER_CAPS,
    TOTAL_CAP,
    LiquidateFunAuthError,
    LiquidateFunBudgetExhausted,
    LiquidateFunClient,
    LiquidateFunKeyMissing,
    LiquidateFunResponseError,
    LiquidateFunUnavailable,
    LiquidateFunUnknownConsumer,
)
from src.research.liquidatefun.freshness import feed_freshness, unhealthy_feeds
from src.research.liquidatefun.marin_client import (
    MarinAuthError,
    MarinClient,
    MarinKeyMissing,
    MarinResponseError,
)

pytestmark = pytest.mark.unit

FAKE_KEY = "unit-test-fake-key"  # audit-ok: AUDIT-002 — placeholder, not a secret

AS_OF = "2026-12-18T02:30:00Z"

# small caps so budget tests stay fast
TEST_CAPS = {"collect": 8, "m5": 3}


def fake_snapshot_payload(alerts=None) -> dict:
    return {
        "meta": {"as_of": AS_OF, "alerts": alerts if alerts is not None else []},
        "coin": "BTC",
        "price": {"last": 95000.0, "change_1h_pct": 0.4, "change_24h_pct": -1.2},
        "liquidations": {"long_1h_usd": 1200000.0, "short_1h_usd": 800000.0,
                          "long_24h_usd": 9000000.0, "short_24h_usd": 7000000.0},
        "open_interest": {"total_usd": 30_000_000_000.0},
        "funding": {"hl_8h": 0.0001},
    }


def ok_body(payload: dict) -> bytes:
    return json.dumps(payload).encode("utf-8")


class FakeTransport:
    """Scripts a sequence of (status, headers, body) or exception responses."""

    def __init__(self, script: List) -> None:
        self.script = list(script)
        self.calls: List[str] = []

    def __call__(self, url, headers, timeout, body=None):
        self.calls.append(url)
        index = min(len(self.calls) - 1, len(self.script) - 1)
        item = self.script[index]
        if isinstance(item, Exception):
            raise item
        return item


def make_client(tmp_path: Path, transport, consumer="collect", **kwargs) -> LiquidateFunClient:
    api_key = kwargs.pop("api_key", FAKE_KEY)
    return LiquidateFunClient(
        api_key,
        consumer=consumer,
        transport=transport,
        sleep=kwargs.pop("sleep", lambda s: None),
        budget_path=tmp_path / "budget.json",
        budget_caps=kwargs.pop("budget_caps", dict(TEST_CAPS)),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Liquidate.Fun client — contract
# ---------------------------------------------------------------------------

class TestLiquidateFunSuccess:
    def test_valid_snapshot_parses_meta(self, tmp_path):
        transport = FakeTransport([
            (200, {}, ok_body(fake_snapshot_payload())),
        ])
        client = make_client(tmp_path, transport)
        resp = client.snapshot("BTC")
        assert resp.status == 200
        assert resp.as_of.year == 2026 and resp.as_of.hour == 2
        assert resp.alerts == []
        assert resp.payload["coin"] == "BTC"
        assert len(transport.calls) == 1

    def test_health_endpoint(self, tmp_path):
        transport = FakeTransport([
            (200, {}, ok_body({"meta": {"as_of": AS_OF, "alerts": []},
                                "feeds": {"snapshot": {"age_s": 30}}})),
        ])
        client = make_client(tmp_path, transport)
        resp = client.health()
        assert resp.status == 200
        assert "/v1/health" in transport.calls[0]
        assert "snapshot" not in transport.calls[0]

    def test_non_empty_alerts_exposed(self, tmp_path):
        alert = {"feed": "binance_liquidations", "age_s": 900}
        transport = FakeTransport([
            (200, {}, ok_body(fake_snapshot_payload(alerts=[alert]))),
        ])
        client = make_client(tmp_path, transport)
        resp = client.snapshot("BTC")
        assert resp.alerts == [alert]

    def test_epoch_as_of_accepted(self, tmp_path):
        payload = fake_snapshot_payload()
        payload["meta"]["as_of"] = 1797561000  # epoch seconds
        transport = FakeTransport([(200, {}, ok_body(payload))])
        client = make_client(tmp_path, transport)
        resp = client.snapshot("BTC")
        assert resp.as_of.year == 2026


class TestLiquidateFunAuthErrors:
    def test_401_raises_without_retry(self, tmp_path):
        transport = FakeTransport([
            (401, {}, b'{"error":"invalid key"}'),
            (200, {}, ok_body(fake_snapshot_payload())),
        ])
        client = make_client(tmp_path, transport)
        with pytest.raises(LiquidateFunAuthError) as excinfo:
            client.snapshot("BTC")
        assert excinfo.value.status == 401
        assert len(transport.calls) == 1  # never retried

    def test_403_raises_without_retry(self, tmp_path):
        transport = FakeTransport([
            (403, {}, b'{"error":"access expired"}'),
            (200, {}, ok_body(fake_snapshot_payload())),
        ])
        client = make_client(tmp_path, transport)
        with pytest.raises(LiquidateFunAuthError) as excinfo:
            client.snapshot("BTC")
        assert excinfo.value.status == 403
        assert len(transport.calls) == 1

    def test_missing_key_fails_before_any_http(self, tmp_path, monkeypatch):
        monkeypatch.delenv("LIQUIDATEFUN_API_KEY", raising=False)
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        client = make_client(tmp_path, transport, api_key=None)
        with pytest.raises(LiquidateFunKeyMissing):
            client.snapshot("BTC")
        assert transport.calls == []  # zero traffic without a key


class TestLiquidateFunRetries:
    def test_429_respects_retry_after(self, tmp_path):
        sleeps: List[float] = []
        transport = FakeTransport([
            (429, {"Retry-After": "7"}, b'{"error":"slow down"}'),
            (200, {}, ok_body(fake_snapshot_payload())),
        ])
        client = make_client(tmp_path, transport, sleep=sleeps.append)
        resp = client.snapshot("BTC")
        assert resp.status == 200
        assert len(transport.calls) == 2
        assert sleeps and sleeps[0] >= 7.0  # Retry-After wins over backoff

    def test_503_retried_then_success(self, tmp_path):
        transport = FakeTransport([
            (503, {}, b"capacity"),
            (503, {}, b"capacity"),
            (200, {}, ok_body(fake_snapshot_payload())),
        ])
        client = make_client(tmp_path, transport)
        resp = client.snapshot("BTC")
        assert resp.status == 200
        assert len(transport.calls) == 3

    def test_retries_exhausted_raise_unavailable(self, tmp_path):
        transport = FakeTransport([(503, {}, b"capacity")])
        client = make_client(tmp_path, transport, max_retries=2)
        with pytest.raises(LiquidateFunUnavailable):
            client.snapshot("BTC")
        assert len(transport.calls) == 3  # initial + 2 retries

    def test_no_sleep_after_final_failed_attempt(self, tmp_path):
        """The loop used to sleep THEN raise — pointless latency pinned down
        by the daemon on every outage. After the last attempt it must raise
        immediately."""
        sleeps: List[float] = []
        transport = FakeTransport([(503, {}, b"capacity")])
        client = make_client(tmp_path, transport, max_retries=2,
                             sleep=sleeps.append)
        with pytest.raises(LiquidateFunUnavailable):
            client.snapshot("BTC")
        assert len(transport.calls) == 3
        # sleeps only between attempts: 2 gaps for 3 attempts, never 3
        assert len(sleeps) == 2

    def test_retry_after_capped_at_120s(self, tmp_path):
        """A hostile/misconfigured Retry-After: 86400 must not park the
        daemon for a day — the header is respected up to the cap."""
        sleeps: List[float] = []
        transport = FakeTransport([
            (429, {"Retry-After": "86400"}, b"limited"),
            (200, {}, ok_body(fake_snapshot_payload())),
        ])
        client = make_client(tmp_path, transport, sleep=sleeps.append)
        client.snapshot("BTC")
        assert sleeps and sleeps[0] <= 120.0

    def test_network_error_retried(self, tmp_path):
        transport = FakeTransport([
            urllib.error.URLError("connection reset"),
            (200, {}, ok_body(fake_snapshot_payload())),
        ])
        client = make_client(tmp_path, transport)
        resp = client.snapshot("BTC")
        assert resp.status == 200
        assert len(transport.calls) == 2


class TestLiquidateFunValidation:
    def test_invalid_json_raises(self, tmp_path):
        transport = FakeTransport([(200, {}, b"<html>not json</html>")])
        client = make_client(tmp_path, transport)
        with pytest.raises(LiquidateFunResponseError):
            client.snapshot("BTC")

    def test_missing_meta_as_of_raises(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body({"coin": "BTC"}) )])
        client = make_client(tmp_path, transport)
        with pytest.raises(LiquidateFunResponseError):
            client.snapshot("BTC")

    def test_unparseable_as_of_raises(self, tmp_path):
        payload = fake_snapshot_payload()
        payload["meta"]["as_of"] = "not-a-date"
        transport = FakeTransport([(200, {}, ok_body(payload))])
        client = make_client(tmp_path, transport)
        with pytest.raises(LiquidateFunResponseError):
            client.snapshot("BTC")


# ---------------------------------------------------------------------------
# Phase 1.1 — per-consumer sub-caps
# ---------------------------------------------------------------------------

class TestConsumerCaps:
    def test_prereg_caps_are_850_150_500_1500(self):
        # amended 2026-12-23 (owner decision): m6 500/day joins the table,
        # total 1 000 -> 1 500 — see the dated prereg note
        assert CONSUMER_CAPS == {"collect": 850, "m5": 150, "m6": 500}
        assert TOTAL_CAP == 1500

    def test_unknown_consumer_refused_before_any_http(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        with pytest.raises(LiquidateFunUnknownConsumer):
            make_client(tmp_path, transport, consumer="unknown-consumer")
        assert transport.calls == []

    def test_consumer_cap_isolates_collect_from_m5(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        caps = {"collect": 2, "m5": 1}
        collector = make_client(tmp_path, transport, consumer="collect", budget_caps=caps)
        m5 = make_client(tmp_path, transport, consumer="m5", budget_caps=caps)
        collector.snapshot("BTC")
        collector.snapshot("BTC")
        with pytest.raises(LiquidateFunBudgetExhausted) as excinfo:
            collector.snapshot("BTC")
        assert excinfo.value.cause == "cap_reached"
        # collect exhausted — m5 still has its own budget in the same file
        resp = m5.snapshot("BTC")
        assert resp.status == 200
        with pytest.raises(LiquidateFunBudgetExhausted):
            m5.snapshot("BTC")
        counts = collector.calls_today()
        assert counts["by_consumer"] == {"collect": 2, "m5": 1}
        assert counts["total"] == 3

    def test_total_cap_binds_even_when_consumer_cap_open(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        caps = {"collect": 5, "m5": 5}  # total 10, but shared file
        collector = make_client(tmp_path, transport, consumer="collect", budget_caps=caps)
        m5 = make_client(tmp_path, transport, consumer="m5", budget_caps=caps)
        for _ in range(5):
            collector.snapshot("BTC")
        for _ in range(5):
            m5.snapshot("BTC")
        # total 10/10 — neither consumer may pass even at zero personal use
        third = make_client(tmp_path, transport, consumer="collect", budget_caps=caps)
        with pytest.raises(LiquidateFunBudgetExhausted):
            third.snapshot("BTC")

    def test_budget_refusal_makes_no_traffic(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        client = make_client(tmp_path, transport, budget_caps={"collect": 1, "m5": 0})
        client.snapshot("BTC")
        before = len(transport.calls)
        with pytest.raises(LiquidateFunBudgetExhausted):
            client.snapshot("BTC")
        assert len(transport.calls) == before

    def test_state_file_shape(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        client = make_client(tmp_path, transport)
        client.snapshot("BTC")
        client.carry("ETH")
        state = json.loads((tmp_path / "budget.json").read_text(encoding="utf-8"))
        assert set(state) >= {"date", "total", "by_consumer", "endpoints"}
        assert state["by_consumer"]["collect"] == 2
        assert state["total"] == 2
        assert state["endpoints"]["/v1/snapshot"] == 1
        assert state["endpoints"]["/v1/carry"] == 1

    def test_budget_persists_across_instances(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        first = make_client(tmp_path, transport)
        first.snapshot("BTC")
        first.snapshot("BTC")
        second = make_client(tmp_path, transport)
        assert second.calls_today()["by_consumer"]["collect"] == 2

    def test_retries_count_against_budget(self, tmp_path):
        transport = FakeTransport([
            (503, {}, b"x"),
            (200, {}, ok_body(fake_snapshot_payload())),
        ])
        client = make_client(tmp_path, transport)
        client.snapshot("BTC")
        assert client.calls_today()["total"] == 2  # every attempt is a server-side call


# ---------------------------------------------------------------------------
# Phase 1.1 — inter-process locking: race to the cap
# ---------------------------------------------------------------------------

def _spend_worker(args) -> None:
    """Module-level worker so multiprocessing spawn can import it.

    Each process burns attempts against the shared budget file; successes
    (spend accepted before the fake HTTP call) are reported back.
    """
    path_str, consumer, attempts, caps, queue = args
    transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
    client = LiquidateFunClient(
        FAKE_KEY, consumer=consumer, transport=transport, sleep=lambda s: None,
        budget_path=Path(path_str), budget_caps=caps)
    successes = 0
    for _ in range(attempts):
        try:
            client.snapshot("BTC")
            successes += 1
        except LiquidateFunBudgetExhausted:
            pass
    queue.put(successes)


class TestInterProcessLock:
    def test_parallel_processes_never_exceed_cap(self, tmp_path):
        """2+ processes racing to spend: final total exactly the cap,
        zero calls beyond it — the lock makes the read-check-write cycle
        atomic across processes."""
        caps = {"collect": 20, "m5": 0}
        budget_path = tmp_path / "budget.json"
        ctx = multiprocessing.get_context("spawn")
        queue = ctx.Queue()
        n_workers = 4
        attempts_each = 15  # 60 attempts against a cap of 20
        workers = [
            ctx.Process(target=_spend_worker,
                        args=((str(budget_path), "collect", attempts_each, caps, queue),))
            for _ in range(n_workers)
        ]
        for w in workers:
            w.start()
        results = [queue.get(timeout=120) for _ in workers]
        for w in workers:
            w.join(timeout=30)
        assert sum(results) == caps["collect"]
        state = json.loads(budget_path.read_text(encoding="utf-8"))
        assert state["total"] == caps["collect"]
        assert state["by_consumer"]["collect"] == caps["collect"]

    def test_lock_timeout_refuses_uncounted(self, tmp_path):
        """A second budget instance blocked on a held lock must refuse with
        budget_lock_timeout instead of proceeding uncounted."""
        from src.research.liquidatefun.client import _FileLock
        budget_path = tmp_path / "budget.json"
        lock_path = budget_path.with_suffix(".lock")
        held = _FileLock(lock_path, timeout_s=1.0)
        held.__enter__()
        try:
            transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
            client = LiquidateFunClient(
                FAKE_KEY, consumer="collect", transport=transport,
                sleep=lambda s: None, budget_path=budget_path,
                budget_caps=dict(TEST_CAPS))
            client._budget._lock_timeout = 0.4  # keep the test fast
            with pytest.raises(LiquidateFunBudgetExhausted) as excinfo:
                client.snapshot("BTC")
            assert excinfo.value.cause == "budget_lock_timeout"
            assert transport.calls == []
        finally:
            held.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# Phase 1.1 — conservative corruption recovery
# ---------------------------------------------------------------------------

def _write_journal(tmp_path: Path, day: str, rows: List[dict]) -> Path:
    journal = tmp_path / f"calls-{day}.jsonl"
    with journal.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    return journal


def _today_str() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class TestCorruptionRecovery:
    def test_healthy_state_no_reconstruction(self, tmp_path):
        """Case ok: valid counter + valid journal — nothing rebuilt."""
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        client = make_client(tmp_path, transport)
        client.snapshot("BTC")
        client.snapshot("BTC")
        state = json.loads((tmp_path / "budget.json").read_text(encoding="utf-8"))
        assert "reconstructed" not in state
        assert client.calls_today()["total"] == 2

    def test_corrupted_counter_rebuilt_from_journal_with_margin(self, tmp_path):
        """Case counter-only corrupted: rebuild from the journal plus the
        +5%-of-cap safety margin per consumer, then keep counting."""
        day = _today_str()
        rows = [{"ts": f"{day}T01:00:00+00:00", "consumer": "collect",
                 "endpoint": "/v1/snapshot"} for _ in range(4)]
        rows.append({"ts": f"{day}T01:05:00+00:00", "consumer": "m5",
                     "endpoint": "/v1/snapshot"})
        _write_journal(tmp_path, day, rows)
        (tmp_path / "budget.json").write_text("{{{{corrupt", encoding="utf-8")
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        client = make_client(tmp_path, transport)
        resp = client.snapshot("BTC")
        assert resp.status == 200  # budget NOT zeroed — but inflated by margin
        state = json.loads((tmp_path / "budget.json").read_text(encoding="utf-8"))
        assert "reconstructed" in state
        collect_margin = int(TEST_CAPS["collect"] * 0.05 + 0.999)  # ceil(0.4) = 1
        m5_margin = int(TEST_CAPS["m5"] * 0.05 + 0.999)  # ceil(0.15) = 1
        # 4 journal entries + margin + the one new spend
        assert state["by_consumer"]["collect"] == 4 + collect_margin + 1
        assert state["by_consumer"]["m5"] == 1 + m5_margin

    def test_counter_and_journal_lost_fails_closed(self, tmp_path):
        """Case both lost: assume the day exhausted — budget_state_lost,
        zero traffic, never restart from zero."""
        (tmp_path / "budget.json").write_text("not json at all", encoding="utf-8")
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        client = make_client(tmp_path, transport)
        with pytest.raises(LiquidateFunBudgetExhausted) as excinfo:
            client.snapshot("BTC")
        assert excinfo.value.cause == "budget_state_lost"
        assert transport.calls == []

    def test_corrupted_counter_corrupted_journal_fails_closed(self, tmp_path):
        """Journal exists but carries no valid rows — same fail-closed."""
        day = _today_str()
        journal = tmp_path / f"calls-{day}.jsonl"
        journal.write_bytes(b"\xff\xfe invalid bytes not json\n")
        (tmp_path / "budget.json").write_text("{{{{corrupt", encoding="utf-8")
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        client = make_client(tmp_path, transport)
        with pytest.raises(LiquidateFunBudgetExhausted) as excinfo:
            client.snapshot("BTC")
        assert excinfo.value.cause == "budget_state_lost"
        assert transport.calls == []

    def test_journal_appended_per_call(self, tmp_path):
        day = _today_str()
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        client = make_client(tmp_path, transport)
        client.snapshot("BTC")
        client.carry("ETH")
        journal = tmp_path / f"calls-{day}.jsonl"
        lines = [json.loads(l) for l in journal.read_text(encoding="utf-8").splitlines() if l.strip()]
        assert len(lines) == 2
        assert lines[0]["consumer"] == "collect"
        assert lines[0]["endpoint"] == "/v1/snapshot"
        assert lines[1]["endpoint"] == "/v1/carry"
        assert all("ts" in row for row in lines)


# ---------------------------------------------------------------------------
# Phase 1.1 — per-feed freshness from the REAL probe health payload
# ---------------------------------------------------------------------------

REAL_HEALTH = Path(__file__).resolve().parents[1] / "data" / "liquidatefun" / "probe" / "health.json"


class TestFeedFreshness:
    def test_real_health_entry_profiles_late_despite_empty_alerts(self):
        """The documented incident: entry profiles was 63 h late with zero
        meta.alerts. The pure function must catch it feed by feed."""
        if not REAL_HEALTH.exists():
            pytest.skip("probe health.json not present locally")
        payload = json.loads(REAL_HEALTH.read_text(encoding="utf-8"))
        assert payload["meta"]["alerts"] == []  # the trap: empty alerts
        states = feed_freshness(payload)
        assert "entry profiles" in states
        entry = states["entry profiles"]
        assert entry["late"] is True
        assert entry["ok"] is False
        assert entry["age_s"] is not None and entry["age_s"] > 60 * 60 * 24

    def test_real_health_core_feeds_ok(self):
        if not REAL_HEALTH.exists():
            pytest.skip("probe health.json not present locally")
        payload = json.loads(REAL_HEALTH.read_text(encoding="utf-8"))
        states = feed_freshness(payload)
        # the data feeds the experiment relies on (M1: resting orders +
        # open interest; M3: funding) must have been fresh at capture —
        # these are the REAL feed names in the /v1/health list
        for feed in ("price", "funding", "resting orders", "open interest",
                     "HL orders"):
            assert feed in states, f"{feed} missing from health"
            assert states[feed]["ok"] is True, f"{feed} unexpectedly late"
        bad = unhealthy_feeds(payload)
        assert "entry profiles" in bad
        assert len(bad) < len(states)

    def test_synthetic_late_flag_and_over_allowance(self):
        payload = {"meta": {"as_of": AS_OF, "alerts": [], "now": AS_OF},
                   "feeds": {
                       "flagged": {"lag_s": 10, "allow_s": 100, "late": True},
                       "over": {"lag_s": 500, "allow_s": 100, "late": False},
                       "fresh": {"lag_s": 5, "allow_s": 100, "late": False},
                   }}
        states = feed_freshness(payload)
        assert states["flagged"]["late"] is True
        assert states["over"]["late"] is True  # lag beyond allowance catches it
        assert states["fresh"]["ok"] is True

    def test_missing_evidence_is_conservatively_late(self):
        payload = {"feeds": {"mystery": {}}}
        states = feed_freshness(payload)
        assert states["mystery"]["late"] is True
        assert states["mystery"]["ok"] is False

    def test_non_dict_feeds_yields_empty(self):
        assert feed_freshness({"meta": {}}) == {}
        assert feed_freshness({}) == {}


# ---------------------------------------------------------------------------
# Marin client
# ---------------------------------------------------------------------------

def fake_marin_payload(content: str = '{"ok": true}') -> dict:
    """OpenAI-compatible chat-completions shape (docs.marin.io §7.7 of the
    prereg): choices[0].message.content plus usage token counts."""
    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion",
        "model": "deepseek-v4.1-flash-1214",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content,
                         "reasoning_content": "fake reasoning trace"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 120, "completion_tokens": 30,
                   "total_tokens": 150},
    }


class FakePostTransport:
    def __init__(self, script: List) -> None:
        self.script = list(script)
        self.calls: List[str] = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append(url)
        index = min(len(self.calls) - 1, len(self.script) - 1)
        item = self.script[index]
        if isinstance(item, Exception):
            raise item
        return item


def make_marin(transport, **kwargs) -> MarinClient:
    return MarinClient(FAKE_KEY, transport=transport,
                       sleep=kwargs.pop("sleep", lambda s: None), **kwargs)


MESSAGES = [{"role": "user", "content": "ping"}]


class TestMarinSuccess:
    def test_valid_completion_parsed(self):
        transport = FakePostTransport([
            (200, {}, ok_body(fake_marin_payload())),
        ])
        client = make_marin(transport)
        resp = client.chat_completion(MESSAGES)
        assert resp.content == '{"ok": true}'
        assert resp.usage["total_tokens"] == 150
        assert resp.finish_reason == "stop"
        assert resp.reasoning == "fake reasoning trace"
        assert resp.model == "deepseek-v4.1-flash-1214"

    def test_default_parameters_are_prereg_fixed(self):
        sent_bodies: List[dict] = []

        def recording_transport(url, headers, body, timeout):
            sent_bodies.append(json.loads(body.decode()))
            return 200, {}, ok_body(fake_marin_payload())

        client = make_marin(recording_transport)
        client.chat_completion(MESSAGES)
        payload = sent_bodies[0]
        assert payload["model"] == "deepseek-v4.1-flash-1214"
        assert payload["temperature"] == 0.0
        assert payload["max_tokens"] == 8000  # §7.7: reasoning eats the same budget


class TestMarinErrors:
    def test_401_not_retried(self):
        transport = FakePostTransport([
            (401, {}, b'{"error":"bad key"}'),
            (200, {}, ok_body(fake_marin_payload())),
        ])
        client = make_marin(transport)
        with pytest.raises(MarinAuthError):
            client.chat_completion(MESSAGES)
        assert len(transport.calls) == 1

    def test_429_retried_with_retry_after(self):
        sleeps: List[float] = []
        transport = FakePostTransport([
            (429, {"Retry-After": "3"}, b"{}"),
            (200, {}, ok_body(fake_marin_payload())),
        ])
        client = make_marin(transport, sleep=sleeps.append)
        resp = client.chat_completion(MESSAGES)
        assert resp.content == '{"ok": true}'
        assert sleeps and sleeps[0] >= 3.0

    def test_500_retried(self):
        transport = FakePostTransport([
            (500, {}, b"internal"),
            (200, {}, ok_body(fake_marin_payload())),
        ])
        client = make_marin(transport)
        resp = client.chat_completion(MESSAGES)
        assert resp.content == '{"ok": true}'
        assert len(transport.calls) == 2

    def test_invalid_json_raises(self):
        transport = FakePostTransport([(200, {}, b"not json")])
        client = make_marin(transport)
        with pytest.raises(MarinResponseError):
            client.chat_completion(MESSAGES)

    def test_missing_choices_raises(self):
        transport = FakePostTransport([(200, {}, ok_body({"id": "x"}))])
        client = make_marin(transport)
        with pytest.raises(MarinResponseError):
            client.chat_completion(MESSAGES)

    def test_missing_key_fails_before_http(self, monkeypatch):
        monkeypatch.delenv("MARIN_API_KEY", raising=False)
        transport = FakePostTransport([(200, {}, ok_body(fake_marin_payload()))])
        client = MarinClient(None, transport=transport, sleep=lambda s: None)
        with pytest.raises(MarinKeyMissing):
            client.chat_completion(MESSAGES)
        assert transport.calls == []


# ---------------------------------------------------------------------------
# M6 v2 consumer (owner decision 2026-12-23): m6 500/day, total 1500
# ---------------------------------------------------------------------------

class TestM6ConsumerCaps:
    def test_m6_exhausted_never_blocks_collect_or_m5(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        caps = {"collect": 4, "m5": 2, "m6": 1}
        collector = make_client(tmp_path, transport, consumer="collect", budget_caps=caps)
        m5 = make_client(tmp_path, transport, consumer="m5", budget_caps=caps)
        m6 = make_client(tmp_path, transport, consumer="m6", budget_caps=caps)
        m6.snapshot("BTC")
        with pytest.raises(LiquidateFunBudgetExhausted):
            m6.snapshot("BTC")
        # m6 is at its cap — collect and m5 still spend normally
        assert collector.snapshot("BTC").status == 200
        assert m5.snapshot("BTC").status == 200

    def test_old_state_without_m6_reads_zero_no_reset(self, tmp_path):
        """A state file written by the pre-m6 image has no 'm6' key: the
        consumer reads as 0 and the day's collect/m5 counts are preserved —
        no reset, no loss."""
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        caps = {"collect": 8, "m5": 3, "m6": 2}
        day = datetime_now_day()
        old_state = {"date": day, "total": 5,
                     "by_consumer": {"collect": 4, "m5": 1},
                     "endpoints": {"/v1/snapshot": 5}}
        (tmp_path / "budget.json").write_text(json.dumps(old_state), encoding="utf-8")
        m6 = make_client(tmp_path, transport, consumer="m6", budget_caps=caps)
        counts = m6.calls_today()
        assert counts["by_consumer"].get("m6", 0) == 0
        # and the first real spend increments from zero — the collect/m5
        # counts survive untouched
        m6.snapshot("BTC")
        state = json.loads((tmp_path / "budget.json").read_text(encoding="utf-8"))
        assert state["by_consumer"]["m6"] == 1
        assert state["by_consumer"]["collect"] == 4
        assert state["by_consumer"]["m5"] == 1
        assert state["total"] == 6

    def test_calls_today_reports_m6_zero_for_old_state(self, tmp_path):
        """calls_today normalizes absent consumers to 0 rather than omitting
        them — a reader never has to guess."""
        day = datetime_now_day()
        old_state = {"date": day, "total": 2,
                     "by_consumer": {"collect": 2},
                     "endpoints": {}}
        (tmp_path / "budget.json").write_text(json.dumps(old_state), encoding="utf-8")
        transport = FakeTransport([(200, {}, ok_body(fake_snapshot_payload()))])
        caps = {"collect": 8, "m5": 3, "m6": 2}
        client = make_client(tmp_path, transport, consumer="collect", budget_caps=caps)
        counts = client.calls_today()
        assert counts["by_consumer"]["m6"] == 0
        assert counts["by_consumer"]["m5"] == 0
        assert counts["by_consumer"]["collect"] == 2


def datetime_now_day() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# M6 v2 endpoints (owner decision 2026-12-23): news/catalysts/context/flow/hl_stops
# ---------------------------------------------------------------------------

def _ok_meta_payload() -> dict:
    return {"meta": {"as_of": AS_OF, "alerts": []}}


class TestM6Endpoints:
    def test_news_passes_documented_params(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body(_ok_meta_payload()))])
        client = make_client(tmp_path, transport)
        client.news(coin="", hours=6, limit=20)
        url = transport.calls[0]
        assert "/v1/news" in url
        assert "hours=6" in url and "limit=20" in url

    def test_catalysts_passes_documented_params(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body(_ok_meta_payload()))])
        client = make_client(tmp_path, transport)
        client.catalysts(only="releases", days_back=1, days_ahead=2,
                         country="USA", importance="high")
        url = transport.calls[0]
        assert "/v1/catalysts" in url
        for fragment in ("only=releases", "days_back=1", "days_ahead=2",
                         "country=USA", "importance=high"):
            assert fragment in url

    def test_context_passes_coin(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body(_ok_meta_payload()))])
        client = make_client(tmp_path, transport)
        client.context("ETH")
        url = transport.calls[0]
        assert "/v1/context" in url and "coin=ETH" in url

    def test_flow_passes_window_params(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body(_ok_meta_payload()))])
        client = make_client(tmp_path, transport)
        client.flow("SOL", minutes=30, bucket=1)
        url = transport.calls[0]
        assert "/v1/flow" in url
        assert "coin=SOL" in url and "minutes=30" in url and "bucket=1" in url

    def test_hl_stops_passes_window_params(self, tmp_path):
        transport = FakeTransport([(200, {}, ok_body(_ok_meta_payload()))])
        client = make_client(tmp_path, transport)
        client.hl_stops("BTC", minutes=15, limit=5, wallets="no")
        url = transport.calls[0]
        assert "/v1/hl_stops" in url
        assert "coin=BTC" in url and "minutes=15" in url
        assert "limit=5" in url and "wallets=no" in url
