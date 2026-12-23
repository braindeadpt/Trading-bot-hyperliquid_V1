"""Liquidate.Fun Phase 5 tests — fixed M4 input package, Marin validation,
paper execution wiring. Synthetic only: zero network, zero LF/Marin calls.
"""
from __future__ import annotations

import ast
import json
import sqlite3
import zlib
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.research.liquidatefun.agent import (
    DECISION_PERIOD_MS,
    LiquidateFunAgent,
    compute_agent_version,
    compute_cost_usd,
)
from src.research.liquidatefun.agent_input import (
    INPUT_VERSION,
    assemble_agent_input,
    canonical_json,
    extract_carry_agent_fragment,
    extract_hl_orders_agent_fragment,
    extract_snapshot_agent_fragment,
    projected_daily_bytes,
    validate_fragment,
)
from src.research.liquidatefun.client import LiquidateFunClient
from src.research.liquidatefun.daemon import PaperDaemon
from src.research.liquidatefun.marin_client import (
    DEFAULT_MODEL,
    MarinResponse,
    MarinResponseError,
    MarinUnavailable,
)
from src.research.liquidatefun.models import COINS
from src.research.liquidatefun.paper import PaperLedger
from src.research.liquidatefun.recorder import Recorder, _SCHEMA

pytestmark = pytest.mark.unit


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def iso(ms_value: int) -> str:
    return datetime.fromtimestamp(ms_value / 1000, timezone.utc).isoformat().replace("+00:00", "Z")


T0 = ms("2026-12-18T12:00:00Z")  # aligned 15-minute boundary
FAKE_KEY = "unit-test-fake-key"  # audit-ok: AUDIT-002 — placeholder, not a secret


def snapshot_payload(coin: str = "BTC") -> dict:
    return {
        "meta": {"as_of": iso(T0 - 30_000), "alerts": [], "now": iso(T0), "coin": coin},
        "price": {"last": 44300.0, "at": iso(T0 - 30_000), "chg_1h": 0.4,
                   "chg_24h": -1.2, "low_24h": 43000.0, "high_24h": 45000.0},
        "liquidations": {
            "1h": {"long_usd": 12e6, "long_n": 20, "short_usd": 4e6,
                    "short_n": 7, "largest_usd": 2e6},
            "24h": {"long_usd": 90e6, "long_n": 130, "short_usd": 70e6,
                     "short_n": 100, "largest_usd": 8e6},
        },
        "flow": {
            "5m": {"perp_buy_usd": 8e6, "perp_sell_usd": 6e6,
                    "perp_net_usd": 2e6, "perp_buy_share": 0.57,
                    "spot_net_usd": 0.4e6, "coinbase_premium_bps": 1.5},
            "1h": {"perp_buy_usd": 50e6, "perp_sell_usd": 46e6,
                    "perp_net_usd": 4e6, "perp_buy_share": 0.52,
                    "spot_net_usd": -0.8e6, "coinbase_premium_bps": -0.5},
        },
        "open_interest": {
            "all_exchanges_usd": 35e9, "all_exchanges_at": iso(T0 - 30_000),
            "chg_1h": 0.2, "chg_24h": -0.8,
            "direct_exchanges_usd": 20e9, "direct_chg_1h": 0.1,
            "direct_chg_24h": -0.6,
            "venues": [{"venue": "Hyperliquid", "usd": 1e9, "chg_1h": 0.1},
                        {"venue": "Binance", "usd": 7e9, "chg_1h": 0.2}],
        },
        "funding_pct": 0.005,
        "accounts_long_pct": 61.0,
        "depth_within_50bp": {
            "bid_usd": 90e6, "ask_usd": 80e6,
            "venues": [{"venue": "Hyperliquid", "bid_usd": 50e6, "ask_usd": 45e6}],
            "not_counted": ["Binance"],
        },
        "walls": [{"side": "bid", "price": 44200.0, "dist_bps": -22.5,
                    "usd": 12e6, "venue": "Hyperliquid", "market": "perp"}],
        "options": {"dvol": 66.0, "front_atm_iv": 0.62, "gamma_flip": 48700.0,
                     "max_pain_front": 45000.0, "front_expiry": "2026-12-20T08:00:00Z",
                     "max_pain_week": 62000.0, "week_expiry": "2026-12-25T08:00:00Z"},
        "liquidation_map": {
            "band_pct": 2, "shorts_above_usd": 70e6, "longs_below_usd": 280e6,
            "bands": [{"band_pct": 1, "shorts_above_usd": 44e6,
                        "longs_below_usd": 14e6, "tilt": 0.5,
                        "site": False, "thin": False},
                       {"band_pct": 2, "shorts_above_usd": 70e6,
                        "longs_below_usd": 280e6, "tilt": -0.6,
                        "site": True, "thin": False}],
            "cluster_above": {"price": 44925, "low": 44925, "high": 44925,
                               "side": "short", "dist_pct": 0.4,
                               "in_range_usd": 8e6, "site_label_usd": 32e6,
                               "cluster": True, "swept": False,
                               "lookback": "12h", "crossed_days": 0.1,
                               "cover": 10.5, "resting_usd": 340e6},
            "cluster_below": None, "level_above": None, "level_below": None,
            "moves": {"spans": [{"over": "1 h", "hours": 1,
                                  "median_pct": 0.2, "p90_pct": 0.8,
                                  "band_pct": 1, "cases": 2000}]},
        },
    }


def hl_orders_payload() -> dict:
    return {
        "meta": {"as_of": iso(T0 - 30_000), "alerts": [], "coin": "BTC"},
        "band_pct": 1.0, "ref_price": 44300.0, "snapshot": iso(T0 - 30_000),
        "forced_flow_within_band": {
            "buy_triggers_usd": 5e6, "sell_triggers_usd": 25e6,
            "resting_bids_usd": 127e6, "resting_asks_usd": 101e6},
        "large_triggers": {"standing": 2, "standing_usd": 3e6,
                            "placed_last_hour": 1, "gone_last_hour": 0},
        "maps": [{"kind": "limit", "side": "bid", "intent": "close",
                   "orders": 10, "wallets": 7, "usd": 20e6,
                   "within_band_usd": 8e6, "orders_within_band": 4}],
    }


def carry_payload() -> dict:
    return {
        "meta": {"as_of": iso(T0 - 30_000), "alerts": [], "coin": "BTC"},
        "coins": [{"coin": "BTC", "exchanges": 20,
                    "highest": {"exchange": "Hyperliquid", "rate_8h_pct": 0.01},
                    "lowest": {"exchange": "Bybit", "rate_8h_pct": 0.004},
                    "gap_8h_pct": 0.006, "gap_a_year_pct": 6.57,
                    "median_8h_pct": 0.006}],
        "exchanges": [{"exchange": "Hyperliquid", "t": "now",
                        "rate_8h_pct": 0.010, "rate_pct": 0.00125,
                        "interval_h": 1.0, "next_funding": iso(T0 + 3600_000)},
                       {"exchange": "Binance", "t": "now", "rate_8h_pct": 0.008,
                        "rate_pct": 0.001, "interval_h": 8.0,
                        "next_funding": iso(T0 + 3600_000)}],
    }


def make_recorder_db(path: Path, as_of_ms: int = T0 - 30_000,
                     ts_fetch_ms: int = T0 - 60_000) -> None:
    con = sqlite3.connect(str(path))
    con.executescript(_SCHEMA)
    for coin in COINS:
        snap = snapshot_payload(coin)
        snap["meta"]["as_of"] = iso(as_of_ms)
        orders = hl_orders_payload()
        orders["meta"]["as_of"] = iso(as_of_ms)
        carry = carry_payload()
        carry["meta"]["as_of"] = iso(as_of_ms)
        rows = (
            ("snapshot_cycles", extract_snapshot_agent_fragment(snap), ts_fetch_ms),
            ("hl_orders_cycles", extract_hl_orders_agent_fragment(orders), ts_fetch_ms),
            ("carry_cycles", extract_carry_agent_fragment(carry), T0 - 5 * 60_000),
        )
        for table, fragment, fetch_ts in rows:
            con.execute(
                f"INSERT INTO {table} (ts_fetch_ms, coin, as_of, age_s, ok, cause,"
                " alerts_json, agent_json) VALUES (?,?,?,?,1,NULL,'[]',?)",
                (fetch_ts, coin, iso(as_of_ms), 1.0, canonical_json(fragment)))
        con.execute("INSERT INTO hl_mids (ts_fetch_ms, coin, mid, ok, cause)"
                    " VALUES (?,?,?,1,NULL)", (T0, coin, 44300.0))
    con.commit()
    con.close()


def make_bot_db(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE candles_1m (symbol TEXT, timestamp_ms INTEGER,"
                " open REAL, high REAL, low REAL, close REAL,"
                " PRIMARY KEY (symbol, timestamp_ms))")
    con.commit()
    con.close()


def write_start_gate(path: Path) -> None:
    path.write_text(json.dumps({"start_date": "2026-12-18",
                                "amendment_commit": "abc",
                                "window_end": "2027-02-07T00:00:00Z"}), encoding="utf-8")


def symbol_obj(action: str = "long", confidence: float = 0.72,
               reason: str = "flow and positioning point the same way",
               sl: float = 1.0, tp: float = 1.5) -> dict:
    return {"action": action, "confidence": confidence, "reason": reason,
            "sl_pct": sl, "tp_pct": tp}


def valid_content() -> str:
    return json.dumps({"decisions": {
        "BTC": symbol_obj("long", 0.72),
        "ETH": symbol_obj("short", 0.65, "downside evidence is coherent"),
        "SOL": symbol_obj("wait", 0.40, "mixed liquidity and flow evidence"),
    }})


class FakeMarin:
    def __init__(self, content: str | None = None, exc: Exception | None = None,
                 usage: dict | None = None) -> None:
        self.content = valid_content() if content is None else content
        self.exc = exc
        self.usage = usage or {"prompt_tokens": 1000, "completion_tokens": 500,
                                "total_tokens": 1500}
        self.calls = []

    def chat_completion(self, messages, **kwargs):
        self.calls.append({"messages": messages, "kwargs": kwargs})
        if self.exc is not None:
            raise self.exc
        return MarinResponse(
            model=DEFAULT_MODEL, content=self.content, finish_reason="stop",
            usage=self.usage, reasoning="synthetic reasoning",
            raw={"model": DEFAULT_MODEL, "usage": self.usage,
                 "choices": [{"message": {"content": self.content}}]})


def make_agent(tmp_path: Path, client: FakeMarin,
               prompt_path: Path | None = None,
               now_ms_value: int = T0 + 5_000) -> LiquidateFunAgent:
    return LiquidateFunAgent(
        client, db_path=tmp_path / "paper.db",
        recorder_db=tmp_path / "recorder.db",
        prompt_path=prompt_path or Path("prompts/lf_agent_v1.md"),
        now_ms=lambda: now_ms_value)


def decision_row(path: Path) -> dict:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    try:
        return dict(con.execute("SELECT * FROM lf_agent_decisions").fetchone())
    finally:
        con.close()


def seed_world(tmp_path: Path) -> None:
    make_recorder_db(tmp_path / "recorder.db")
    make_bot_db(tmp_path / "bot.db")


# ---------------------------------------------------------------------------
# Input package and recorder fragments
# ---------------------------------------------------------------------------

def test_real_shape_fragments_validate_and_projected_size_is_under_20mb_day():
    snap = extract_snapshot_agent_fragment(snapshot_payload())
    orders = extract_hl_orders_agent_fragment(hl_orders_payload())
    carry = extract_carry_agent_fragment(carry_payload())
    assert validate_fragment("snapshot", snap) == []
    assert validate_fragment("hl_orders", orders) == []
    assert validate_fragment("carry", carry) == []
    # Real probe shape: SOL options exist but dvol can legitimately be null.
    # That is data availability, not a missing contract field, and must not
    # veto the whole input package.
    sol_snap = extract_snapshot_agent_fragment(snapshot_payload("SOL"))
    sol_snap["options"]["dvol"] = None
    assert validate_fragment("snapshot", sol_snap) == []
    projection = projected_daily_bytes(
        len(canonical_json(snap).encode("utf-8")),
        len(canonical_json(orders).encode("utf-8")),
        len(canonical_json(carry).encode("utf-8")),
        2_000)
    assert projection["total"] < 20_000_000


def test_assembled_package_uses_only_as_of_at_or_before_decision_time(tmp_path):
    make_recorder_db(tmp_path / "recorder.db", as_of_ms=T0 + 1_000)
    res = assemble_agent_input(tmp_path / "recorder.db", T0)
    assert any("lookahead_snapshot" in c for c in res.causes)
    assert any("lookahead_hl_orders" in c for c in res.causes)

    make_recorder_db(tmp_path / "recorder2.db", as_of_ms=T0 - 30_000)
    ok = assemble_agent_input(tmp_path / "recorder2.db", T0)
    assert ok.causes == []
    assert ok.payload["input_version"] == INPUT_VERSION
    assert set(ok.payload["coins"]) == set(COINS)
    btc = ok.payload["coins"]["BTC"]
    assert btc["snapshot"]["price"]["last"] == 44300.0
    assert btc["snapshot"]["taker_flow"]["5m"]["coinbase_premium_bps"] == 1.5
    assert btc["hl_orders"]["forced_flow_within_band"]["sell_triggers_usd"] == 25e6
    assert btc["carry"]["exchanges"][0]["exchange"] == "Hyperliquid"


def _prepare_carry_age_at_slot45(tmp_path: Path, carry_age_ms: int) -> int:
    """Fresh snapshot/hl_orders at the :45 slot; carry exactly carry_age old."""
    slot45 = T0 + 45 * 60_000
    make_recorder_db(tmp_path / "recorder.db")
    fresh_asof = slot45 - 30_000
    fresh_fetch = slot45 - 60_000
    carry_ts = slot45 - carry_age_ms
    con = sqlite3.connect(str(tmp_path / "recorder.db"))
    for table in ("snapshot_cycles", "hl_orders_cycles"):
        con.execute(f"UPDATE {table} SET ts_fetch_ms=?, as_of=?",
                    (fresh_fetch, iso(fresh_asof)))
    con.execute("UPDATE carry_cycles SET ts_fetch_ms=?, as_of=?",
                (carry_ts, iso(carry_ts)))
    con.commit(); con.close()
    return slot45


def test_slot45_carry_45min_decides(tmp_path):
    slot45 = _prepare_carry_age_at_slot45(tmp_path, 45 * 60_000)
    client = FakeMarin()
    agent = make_agent(tmp_path, client, now_ms_value=slot45)
    out = agent.decide_once()
    assert out["cycle_ts_ms"] == slot45
    assert out["decision_status"] == "decided"
    assert len(client.calls) == 1
    agent.close()


def test_slot45_carry_71min_is_not_decided(tmp_path):
    slot45 = _prepare_carry_age_at_slot45(tmp_path, 71 * 60_000)
    client = FakeMarin()
    agent = make_agent(tmp_path, client, now_ms_value=slot45)
    out = agent.decide_once()
    assert out["cycle_ts_ms"] == slot45
    assert out["decision_status"] == "not_decided"
    assert "stale_carry" in out["cause"]
    assert client.calls == []
    agent.close()


def test_recorder_stores_compact_agent_json_without_extra_api_calls(tmp_path):
    mapping = {
        "/v1/snapshot": (200, {}, json.dumps(snapshot_payload()).encode()),
        "/v1/hl_orders": (200, {}, json.dumps(hl_orders_payload()).encode()),
        "/v1/carry": (200, {}, json.dumps(carry_payload()).encode()),
    }

    class FakeTransport:
        def __init__(self):
            self.calls = []

        def __call__(self, url, headers, timeout, body=None):
            self.calls.append(url)
            for path, item in mapping.items():
                if path in url:
                    return item
            raise AssertionError(url)

    transport = FakeTransport()
    client = LiquidateFunClient(
        FAKE_KEY, consumer="collect", transport=transport,
        sleep=lambda s: None, budget_path=tmp_path / "budget.json",
        budget_caps={"collect": 50, "m5": 5})
    rec = Recorder(client, db_path=tmp_path / "recorder.db", coins=("BTC",),
                   now_ms=lambda: T0, sleep_s=lambda s: None)
    rec.fetch_snapshot("BTC")
    rec.fetch_hl_orders("BTC")
    rec.fetch_carry("BTC")
    assert len(transport.calls) == 3  # the three cycles the recorder already had
    con = sqlite3.connect(str(tmp_path / "recorder.db"))
    try:
        for table in ("snapshot_cycles", "hl_orders_cycles", "carry_cycles"):
            raw = con.execute(f"SELECT agent_json FROM {table}").fetchone()[0]
            assert raw and json.loads(raw)
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Marin output validation, failures, cost, versioning
# ---------------------------------------------------------------------------

def test_valid_marin_call_writes_cost_reasoning_raw_response_and_actions(tmp_path):
    seed_world(tmp_path)
    client = FakeMarin()
    agent = make_agent(tmp_path, client)
    out = agent.decide_once()
    assert out["decision_status"] == "decided"
    assert len(client.calls) == 1
    assert client.calls[0]["kwargs"]["model"] == DEFAULT_MODEL
    assert client.calls[0]["kwargs"]["temperature"] == 0.0
    assert client.calls[0]["kwargs"]["max_tokens"] == 8000
    assert client.calls[0]["kwargs"]["response_format"]["json_schema"]["strict"] is True

    row = decision_row(tmp_path / "paper.db")
    assert row["decision_status"] == "decided"
    assert row["tokens_in"] == 1000 and row["tokens_out"] == 500
    assert compute_cost_usd(1000, 500) == pytest.approx(0.000107)
    assert row["cost_usd"] == pytest.approx(compute_cost_usd(1000, 500))
    assert row["reasoning"] == "synthetic reasoning"
    assert row["raw_response_json"]
    actions = json.loads(row["final_actions_json"])
    assert actions["BTC"]["action"] == "long"
    assert actions["BTC"]["sl_pct"] == 1.0 and actions["BTC"]["tp_pct"] == 1.5
    assert actions["SOL"]["action"] == "wait"
    payload = json.loads(zlib.decompress(row["input_zlib"]).decode("utf-8"))
    assert payload["input_version"] == INPUT_VERSION
    agent.close()


def test_invalid_json_degrades_every_symbol_to_wait(tmp_path):
    seed_world(tmp_path)
    agent = make_agent(tmp_path, FakeMarin(content="not json"))
    out = agent.decide_once()
    assert out["decision_status"] == "decided"
    row = decision_row(tmp_path / "paper.db")
    assert row["cause"] == "invalid_json"
    actions = json.loads(row["final_actions_json"])
    assert {c: a["action"] for c, a in actions.items()} == {"BTC": "wait", "ETH": "wait", "SOL": "wait"}
    assert all(a["cause"] == "invalid_json" for a in actions.values())
    agent.close()


def test_wrong_sl_tp_degrades_to_wait(tmp_path):
    seed_world(tmp_path)
    doc = json.loads(valid_content())
    doc["decisions"]["BTC"] = symbol_obj(sl=0.9)
    agent = make_agent(tmp_path, FakeMarin(content=json.dumps(doc)))
    agent.decide_once()
    actions = json.loads(decision_row(tmp_path / "paper.db")["final_actions_json"])
    assert actions["BTC"]["action"] == "wait"
    assert actions["BTC"]["cause"] == "invalid_exit_bounds"
    assert actions["ETH"]["action"] == "short"
    agent.close()


def test_confidence_059_directional_degrades_to_wait(tmp_path):
    seed_world(tmp_path)
    doc = json.loads(valid_content())
    doc["decisions"]["BTC"] = symbol_obj(confidence=0.59)
    agent = make_agent(tmp_path, FakeMarin(content=json.dumps(doc)))
    agent.decide_once()
    actions = json.loads(decision_row(tmp_path / "paper.db")["final_actions_json"])
    assert actions["BTC"]["action"] == "wait"
    assert actions["BTC"]["cause"] == "low_confidence"
    assert actions["BTC"]["model_confidence"] == pytest.approx(0.59)
    agent.close()


def test_non_finite_confidence_degrades_to_wait(tmp_path):
    seed_world(tmp_path)
    doc = json.loads(valid_content())
    doc["decisions"]["BTC"]["confidence"] = float("nan")
    # Python json.dumps emits NaN and json.loads accepts it; validation must not.
    agent = make_agent(tmp_path, FakeMarin(content=json.dumps(doc)))
    agent.decide_once()
    actions = json.loads(decision_row(tmp_path / "paper.db")["final_actions_json"])
    assert actions["BTC"]["action"] == "wait"
    assert actions["BTC"]["cause"] == "invalid_confidence"
    agent.close()


def test_missing_reason_degrades_to_wait(tmp_path):
    seed_world(tmp_path)
    doc = json.loads(valid_content())
    doc["decisions"]["BTC"]["reason"] = ""
    agent = make_agent(tmp_path, FakeMarin(content=json.dumps(doc)))
    agent.decide_once()
    actions = json.loads(decision_row(tmp_path / "paper.db")["final_actions_json"])
    assert actions["BTC"]["action"] == "wait"
    assert actions["BTC"]["cause"] == "missing_reason"
    agent.close()


@pytest.mark.parametrize("exc,expected", [
    (TimeoutError("timed out"), "marin_timeout"),
    (MarinUnavailable("chat/completions failed after 4 attempts: chat/completions HTTP 429"),
     "marin_http_429"),
    (MarinResponseError("chat/completions unexpected HTTP 402: credit exhausted"),
     "credit_exhausted"),
])
def test_timeout_429_and_credit_exhaustion_are_not_decided_never_backfilled(
        tmp_path, exc, expected):
    seed_world(tmp_path)
    agent = make_agent(tmp_path, FakeMarin(exc=exc))
    out = agent.decide_once()
    assert out["decision_status"] == "not_decided"
    assert out["cause"] == expected
    row = decision_row(tmp_path / "paper.db")
    assert row["decision_status"] == "not_decided"
    assert row["cause"] == expected
    assert row["raw_response_json"] is None
    actions = json.loads(row["final_actions_json"])
    assert all(a["action"] == "wait" for a in actions.values())
    # a second evaluation of the same cycle must not retry/backfill or pay again
    again = agent.decide_once()
    assert again["status"] == "existing"
    assert len(agent.client.calls) == 1
    agent.close()


def test_model_mismatch_is_not_decided(tmp_path):
    seed_world(tmp_path)
    client = FakeMarin()
    original = client.chat_completion

    def wrong_model(messages, **kwargs):
        out = original(messages, **kwargs)
        out.model = "other-model"
        return out

    client.chat_completion = wrong_model
    agent = make_agent(tmp_path, client)
    out = agent.decide_once()
    assert out["decision_status"] == "not_decided"
    assert out["cause"] == "model_mismatch"
    agent.close()


def test_prompt_change_produces_new_agent_version(tmp_path):
    seed_world(tmp_path)
    p2 = tmp_path / "prompt_v2.md"
    p2.write_text(Path("prompts/lf_agent_v1.md").read_text(encoding="utf-8") + "\nsmall owner-approved clarification\n",
                  encoding="utf-8")
    a1 = make_agent(tmp_path, FakeMarin())
    a2 = make_agent(tmp_path, FakeMarin(), prompt_path=p2)
    assert a1.agent_version != a2.agent_version
    assert a1.agent_version == compute_agent_version(
        a1.model, a1.params, a1.prompt_sha256, INPUT_VERSION)
    a1.close(); a2.close()


def test_degraded_input_never_calls_marin_and_is_not_decided(tmp_path):
    # no recorder.db at all
    client = FakeMarin()
    agent = make_agent(tmp_path, client)
    out = agent.decide_once()
    assert out["decision_status"] == "not_decided"
    assert "input_unavailable" in out["cause"]
    assert client.calls == []
    agent.close()


def test_low_estimated_credit_alerts_once_per_day(tmp_path):
    seed_world(tmp_path)
    messages = []
    client = FakeMarin()
    agent = LiquidateFunAgent(
        client, db_path=tmp_path / "paper.db",
        recorder_db=tmp_path / "recorder.db",
        prompt_path=Path("prompts/lf_agent_v1.md"),
        now_ms=lambda: T0 + 5_000,
        notifier=messages.append,
        initial_credit_usd=5.00005)
    agent.decide_once()
    assert len(messages) == 1
    assert "crédito Marin estimado" in messages[0]
    agent._maybe_alert_low_credit(T0 + 5_000)
    assert len(messages) == 1  # rate-limited per UTC day
    agent.close()


def test_low_credit_alert_sums_m4_and_m5_shared_credit(tmp_path):
    """The $30 Marin credit is shared: M5 session costs must count toward the
    alert estimate — M4-only accounting overstates the remaining balance."""
    import sqlite3 as _sq
    seed_world(tmp_path)
    messages = []
    client = FakeMarin()
    # initial credit chosen so M4-only cost stays comfortably above the alert
    # threshold, but M4+M5 combined crosses it
    agent = LiquidateFunAgent(
        client, db_path=tmp_path / "paper.db",
        recorder_db=tmp_path / "recorder.db",
        prompt_path=Path("prompts/lf_agent_v1.md"),
        now_ms=lambda: T0 + 5_000,
        notifier=messages.append,
        initial_credit_usd=5.05)
    # seed m5.db with session costs that push the combined total over the line
    m5_dir = tmp_path / "m5"
    m5_dir.mkdir(exist_ok=True)
    con = _sq.connect(str(m5_dir / "m5.db"))
    con.execute("CREATE TABLE lf_m5_sessions (cost_usd REAL)")
    con.execute("INSERT INTO lf_m5_sessions VALUES (4.9)")
    con.commit()
    con.close()
    m4_spend = agent._m5_cost_usd()
    assert m4_spend == 4.9  # the reader sees the M5 half
    agent.decide_once()
    assert len(messages) == 1
    assert "M4+M5" in messages[0] and "M5 4.9" in messages[0]
    agent.close()


def test_m5_cost_fail_soft_when_db_missing_or_migrating(tmp_path):
    """A missing/malformed m5.db degrades to M4-only accounting — it must
    never crash a decision cycle nor suppress the alert permanently."""
    seed_world(tmp_path)
    client = FakeMarin()
    agent = LiquidateFunAgent(
        client, db_path=tmp_path / "paper.db",
        recorder_db=tmp_path / "recorder.db",
        prompt_path=Path("prompts/lf_agent_v1.md"),
        now_ms=lambda: T0 + 5_000,
        notifier=lambda m: None,
        initial_credit_usd=5.0)
    assert agent._m5_cost_usd() == 0.0  # no m5/ directory at all
    m5_dir = tmp_path / "m5"
    m5_dir.mkdir(exist_ok=True)
    (m5_dir / "m5.db").write_bytes(b"not a sqlite database")
    assert agent._m5_cost_usd() == 0.0  # corrupt — fail soft, no raise
    agent.close()


def test_low_credit_alert_sums_m4_m5_and_m6_shared_credit(tmp_path):
    """M6 uses the same Marin credit: its decision costs must count in the
    low-credit alert, fail-soft when m6.db is absent/corrupt."""
    import sqlite3 as _sq
    seed_world(tmp_path)
    messages = []
    client = FakeMarin()
    agent = LiquidateFunAgent(
        client, db_path=tmp_path / "paper.db",
        recorder_db=tmp_path / "recorder.db",
        prompt_path=Path("prompts/lf_agent_v1.md"),
        now_ms=lambda: T0 + 5_000,
        notifier=messages.append,
        initial_credit_usd=5.05)
    m6_dir = tmp_path / "m6"
    m6_dir.mkdir(exist_ok=True)
    con = _sq.connect(str(m6_dir / "m6.db"))
    con.execute("CREATE TABLE lf_m6_decisions (cost_usd REAL)")
    con.execute("INSERT INTO lf_m6_decisions VALUES (4.9)")
    con.commit()
    con.close()
    assert agent._m6_cost_usd() == 4.9
    agent.decide_once()
    assert len(messages) == 1
    assert "M4+M5+M6" in messages[0] and "M6 4.9" in messages[0]
    agent.close()


def test_m6_cost_fail_soft_when_db_missing_or_migrating(tmp_path):
    seed_world(tmp_path)
    agent = LiquidateFunAgent(
        FakeMarin(), db_path=tmp_path / "paper.db",
        recorder_db=tmp_path / "recorder.db",
        prompt_path=Path("prompts/lf_agent_v1.md"),
        now_ms=lambda: T0 + 5_000,
        notifier=lambda m: None,
        initial_credit_usd=5.0)
    assert agent._m6_cost_usd() == 0.0
    m6_dir = tmp_path / "m6"
    m6_dir.mkdir(exist_ok=True)
    (m6_dir / "m6.db").write_bytes(b"not a sqlite database")
    assert agent._m6_cost_usd() == 0.0
    agent.close()


def test_agent_module_imports_no_orders_or_execution_client():
    tree = ast.parse(Path("src/research/liquidatefun/agent.py").read_text(encoding="utf-8"))
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    forbidden = ("exchange", "order", "execution", "core.engine", "core.portfolio")
    assert not [name for name in imported
                if any(part in name.lower() for part in forbidden)]
    # Equally important: the M4 decision layer must never call Liquidate.Fun
    # directly; only the recorder owns that API budget.
    assert "client" not in imported
    assert "liquidatefun.client" not in imported


# ---------------------------------------------------------------------------
# Paper execution wiring — same ledger/kill/maturity machinery as M1–M3
# ---------------------------------------------------------------------------

def test_m4_agent_decision_opens_paper_position_with_agent_version(tmp_path):
    seed_world(tmp_path)
    write_start_gate(tmp_path / "experiment_start.json")
    client = FakeMarin()
    agent = make_agent(tmp_path, client)
    agent.decide_once()

    ledger = PaperLedger(db_path=tmp_path / "paper.db", now_ms=lambda: T0)
    daemon = PaperDaemon(
        ledger, recorder_db=tmp_path / "recorder.db", bot_db=tmp_path / "bot.db",
        thetas_path=tmp_path / "thetas.json",
        start_path=tmp_path / "experiment_start.json",
        models=("M4",), now_ms=lambda: T0, sleep_s=lambda s: None)
    summary = daemon.run_cycle(T0)
    assert summary["dry"] is False
    pos = ledger.get_open_position("M4", "BTC")
    assert pos is not None
    assert pos["side"] == "long"
    assert pos["agent_version"] == agent.agent_version
    row = ledger.connect().execute(
        "SELECT * FROM lf_decisions WHERE model='M4' AND symbol='BTC'"
        " ORDER BY id DESC LIMIT 1").fetchone()
    assert row["decision"] == "long"
    assert row["agent_version"] == agent.agent_version
    assert json.loads(row["detail_json"])["agent_reason"]
    daemon.close(); ledger.close(); agent.close()


def test_m4_real_decision_instant_uses_rows_collected_after_slot_boundary(tmp_path):
    """Regression for the operational race: recorder rows for the boundary are
    necessarily written seconds after it. The slot id stays exact, but the
    anti-look-ahead/freshness instant is the real decision time."""
    seed_world(tmp_path)
    write_start_gate(tmp_path / "experiment_start.json")
    con = sqlite3.connect(str(tmp_path / "recorder.db"))
    for table in ("snapshot_cycles", "hl_orders_cycles", "carry_cycles"):
        con.execute(f"UPDATE {table} SET ts_fetch_ms=?, as_of=?",
                    (T0 + 30_000, iso(T0 + 25_000)))
    con.execute("UPDATE hl_mids SET ts_fetch_ms=?", (T0 + 30_000,))
    con.commit(); con.close()

    eval_now = T0 + 45_000
    agent = make_agent(tmp_path, FakeMarin(), now_ms_value=eval_now)
    out = agent.decide_once()
    assert out["decision_status"] == "decided"
    assert out["cycle_ts_ms"] == T0  # slot id remains the aligned 15-min cycle

    ledger = PaperLedger(db_path=tmp_path / "paper.db", now_ms=lambda: eval_now)
    daemon = PaperDaemon(
        ledger, recorder_db=tmp_path / "recorder.db", bot_db=tmp_path / "bot.db",
        thetas_path=tmp_path / "thetas.json",
        start_path=tmp_path / "experiment_start.json",
        models=("M4",), now_ms=lambda: eval_now, sleep_s=lambda s: None)
    daemon.run_cycle(eval_now,
                     agent_cycle_ts_ms=out["cycle_ts_ms"],
                     m4_entries_enabled=False)
    assert ledger.get_open_position("M4", "BTC") is None  # existing rows never re-enter
    daemon.run_cycle(eval_now,
                     agent_cycle_ts_ms=out["cycle_ts_ms"],
                     m4_entries_enabled=True)
    pos = ledger.get_open_position("M4", "BTC")
    assert pos is not None
    assert pos["entry_ts_ms"] == eval_now
    daemon.close(); ledger.close(); agent.close()


def test_m4_does_not_reuse_an_older_agent_decision_on_a_later_cycle(tmp_path):
    seed_world(tmp_path)
    write_start_gate(tmp_path / "experiment_start.json")
    agent = make_agent(tmp_path, FakeMarin())
    agent.decide_once()
    ledger = PaperLedger(db_path=tmp_path / "paper.db", now_ms=lambda: T0 + DECISION_PERIOD_MS)
    daemon = PaperDaemon(
        ledger, recorder_db=tmp_path / "recorder.db", bot_db=tmp_path / "bot.db",
        thetas_path=tmp_path / "thetas.json",
        start_path=tmp_path / "experiment_start.json",
        models=("M4",), now_ms=lambda: T0 + DECISION_PERIOD_MS,
        sleep_s=lambda s: None)
    later = T0 + DECISION_PERIOD_MS
    daemon.run_cycle(later)
    assert ledger.get_open_position("M4", "BTC") is None
    row = ledger.connect().execute(
        "SELECT * FROM lf_decisions WHERE model='M4' AND symbol='BTC'"
        " ORDER BY id DESC LIMIT 1").fetchone()
    assert row["decision"] == "not_decided"
    assert row["cause"] == "stale_agent_decision"
    daemon.close(); ledger.close(); agent.close()
