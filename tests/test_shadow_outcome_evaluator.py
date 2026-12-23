"""Intensive tests for the shadow outcome evaluator.

Hand-computed expected values for every deterministic case. Property checks
use a fixed seed. Promotion decisions will eventually depend on these numbers.
"""

from __future__ import annotations

import dataclasses
import json
import os
import random
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.data.database import Candle
from src.data.research_database import ResearchDatabase
from src.research import shadow_outcome_evaluator
from src.research.shadow_outcome_evaluator import (
    EXIT_GAP_SL,
    EXIT_GAP_TP,
    EXIT_SL,
    EXIT_TIMEOUT,
    EXIT_TP,
    SKIP_INSUFFICIENT_CANDLES,
    SKIP_MISSING_BRACKET,
    aggregate_scoreboard,
    clustered_episode_count,
    independent_outcomes,
    evaluate_shadow_decisions,
    format_scoreboard_table,
    resolve_candle_exit,
    resolve_max_hold_ms,
    simulate_decision,
)
from src.research.shadow_recorder import (
    ShadowDecision,
    ShadowRecorder,
    build_enriched_market_snapshot,
    extract_bracket_params,
    parse_market_snapshot,
)
from src.strategies.base import MarketEvent, Signal
from src.utils.config import Config

pytestmark = [pytest.mark.unit, pytest.mark.integration_offline]


@pytest.fixture(autouse=True)
def _synthetic_strategy_horizons(monkeypatch: pytest.MonkeyPatch) -> None:
    """Made-up strategy names need an explicit horizon to be evaluated."""
    for name in ("TestStrat", "OBS", "SnapStrat"):
        monkeypatch.setitem(
            shadow_outcome_evaluator.DEFAULT_MAX_HOLD_MS, name, 6 * 3_600_000
        )


def _candle(
    ts: int,
    o: float,
    h: float,
    l: float,  # noqa: E741
    c: float,
    symbol: str = "BTC",
) -> Candle:
    return Candle(
        symbol=symbol,
        timestamp_ms=ts,
        open=o,
        high=h,
        low=l,
        close=c,
        volume=1.0,
    )


def _decision(
    *,
    side: str = "long",
    price: float = 100.0,
    stop: float = 0.01,
    take: float = 0.02,
    size: float = 0.01,
    ts: int = 1_000_000,
    strategy: str = "TestStrat",
    would_enter: bool = True,
    include_bracket: bool = True,
    row_id: int = 1,
) -> ShadowDecision:
    if include_bracket:
        snap = build_enriched_market_snapshot(
            price=price,
            confidence=0.7,
            stop_loss_pct=stop,
            take_profit_pct=take,
            size_pct=size,
            metadata={"k": "v"},
        )
    else:
        snap = {"price": price, "confidence": 0.7}
    return ShadowDecision(
        symbol="BTC",
        strategy=strategy,
        variant="phase08_shadow",
        side=side,
        would_enter=would_enter,
        reason="entry_signal",
        timestamp_ms=ts,
        market_snapshot=snap,
        row_id=row_id,
    )


# ── a. TP hit cleanly ────────────────────────────────────────────────────────

def test_a_tp_hit_cleanly_long_hand_computed() -> None:
    # Entry 100, stop 1%, TP 2% → SL=99, TP=102
    # Candle at +3min: range 100.5–102.5, closes 102.2 → TP at 102
    entry_ts = 1_000_000
    d = _decision(side="long", price=100.0, stop=0.01, take=0.02, ts=entry_ts)
    candles = [
        _candle(entry_ts + 60_000, 100.0, 100.5, 99.8, 100.2),
        _candle(entry_ts + 120_000, 100.2, 101.0, 100.0, 100.8),
        _candle(entry_ts + 180_000, 100.8, 102.5, 100.5, 102.2),
    ]
    out = simulate_decision(d, candles, max_hold_ms=6 * 3600_000)
    assert out.evaluated is True
    assert out.exit_reason == EXIT_TP
    assert out.exit_price == pytest.approx(102.0)
    # pnl_pct = (102-100)/100 = 0.02; R = 0.02/0.01 = 2.0
    assert out.pnl_pct == pytest.approx(0.02)
    assert out.r_multiple == pytest.approx(2.0)
    assert out.hold_minutes == pytest.approx(3.0)


# ── b. SL hit cleanly → R = -1.0 ─────────────────────────────────────────────

def test_b_sl_hit_cleanly_long_r_equals_minus_one() -> None:
    entry_ts = 1_000_000
    d = _decision(side="long", price=100.0, stop=0.01, take=0.02, ts=entry_ts)
    candles = [
        _candle(entry_ts + 60_000, 100.0, 100.2, 98.8, 99.7),  # low=98.8 ≤ SL=99
    ]
    out = simulate_decision(d, candles, max_hold_ms=6 * 3600_000)
    assert out.exit_reason == EXIT_SL
    assert out.exit_price == pytest.approx(99.0)
    assert out.r_multiple == pytest.approx(-1.0)
    assert out.hold_minutes == pytest.approx(1.0)


# ── c. BOTH SL and TP in one candle → SL (conservative) ──────────────────────

def test_c_conservative_both_sl_and_tp_in_one_candle_resolves_as_sl() -> None:
    """CONSERVATIVE AMBIGUITY RULE: dual-touch candle → assume SL first."""
    entry_ts = 1_000_000
    d = _decision(side="long", price=100.0, stop=0.01, take=0.02, ts=entry_ts)
    # Single candle spans 98–103 — both SL(99) and TP(102) touched
    candles = [_candle(entry_ts + 60_000, 100.0, 103.0, 98.0, 101.0)]
    out = simulate_decision(d, candles, max_hold_ms=6 * 3600_000)
    assert out.exit_reason == EXIT_SL
    assert out.exit_price == pytest.approx(99.0)
    assert out.r_multiple == pytest.approx(-1.0)


# ── d. Gap-through SL at open → fill at open, R < -1 ─────────────────────────

def test_d_gap_through_sl_long_filled_at_open_worse_than_minus_one_r() -> None:
    entry_ts = 1_000_000
    d = _decision(side="long", price=100.0, stop=0.01, take=0.02, ts=entry_ts)
    # Open at 98.0 < SL 99 → gap fill at 98
    candles = [_candle(entry_ts + 60_000, 98.0, 98.5, 97.5, 98.2)]
    out = simulate_decision(d, candles, max_hold_ms=6 * 3600_000)
    assert out.exit_reason == EXIT_GAP_SL
    assert out.exit_price == pytest.approx(98.0)
    # pnl = (98-100)/100 = -0.02; R = -0.02/0.01 = -2.0
    assert out.r_multiple == pytest.approx(-2.0)
    assert out.r_multiple < -1.0


# ── e. Gap-through TP at open → fill at open, R better than planned ──────────

def test_e_gap_through_tp_long_filled_at_open_better_than_planned() -> None:
    entry_ts = 1_000_000
    d = _decision(side="long", price=100.0, stop=0.01, take=0.02, ts=entry_ts)
    # Planned TP=102 (2R). Open gaps to 104 → fill at 104 = 4R
    candles = [_candle(entry_ts + 60_000, 104.0, 104.5, 103.5, 104.2)]
    out = simulate_decision(d, candles, max_hold_ms=6 * 3600_000)
    assert out.exit_reason == EXIT_GAP_TP
    assert out.exit_price == pytest.approx(104.0)
    assert out.r_multiple == pytest.approx(4.0)
    assert out.r_multiple > 2.0  # better than planned 2R


# ── f. Max-hold timeout between levels ───────────────────────────────────────

def test_f_timeout_exit_at_close_pnl_sign_both_ways() -> None:
    entry_ts = 1_000_000
    max_hold = 3 * 60_000  # 3 minutes

    # Long, timeout with close above entry → positive pnl
    d_long = _decision(side="long", price=100.0, stop=0.05, take=0.10, ts=entry_ts)
    candles_up = [
        _candle(entry_ts + 60_000, 100.0, 100.5, 99.8, 100.3),
        _candle(entry_ts + 120_000, 100.3, 100.8, 100.1, 100.6),
        _candle(entry_ts + 180_000, 100.6, 101.0, 100.4, 100.9),  # hits deadline
    ]
    out_up = simulate_decision(d_long, candles_up, max_hold_ms=max_hold)
    assert out_up.exit_reason == EXIT_TIMEOUT
    assert out_up.exit_price == pytest.approx(100.9)
    assert out_up.pnl_pct > 0

    # Long, timeout with close below entry → negative pnl
    candles_dn = [
        _candle(entry_ts + 60_000, 100.0, 100.2, 99.5, 99.7),
        _candle(entry_ts + 120_000, 99.7, 99.9, 99.3, 99.4),
        _candle(entry_ts + 180_000, 99.4, 99.6, 99.0, 99.2),
    ]
    out_dn = simulate_decision(d_long, candles_dn, max_hold_ms=max_hold)
    assert out_dn.exit_reason == EXIT_TIMEOUT
    assert out_dn.exit_price == pytest.approx(99.2)
    assert out_dn.pnl_pct < 0


# ── g. Missing candles → insufficient_candles ────────────────────────────────

def test_g_missing_candles_skipped_insufficient() -> None:
    d = _decision(side="long", price=100.0, stop=0.01, take=0.02)
    out = simulate_decision(d, [], max_hold_ms=6 * 3600_000)
    assert out.evaluated is False
    assert out.skip_reason == SKIP_INSUFFICIENT_CANDLES


# ── h. Old-format row without stops ──────────────────────────────────────────

def test_h_old_format_row_missing_bracket_params() -> None:
    d = _decision(include_bracket=False)
    out = simulate_decision(
        d,
        [_candle(d.timestamp_ms + 60_000, 100.0, 101.0, 99.0, 100.5)],
        max_hold_ms=6 * 3600_000,
    )
    assert out.evaluated is False
    assert out.skip_reason == SKIP_MISSING_BRACKET
    assert extract_bracket_params(d.market_snapshot) is None


# ── i. Short-side mirrors of a–d ─────────────────────────────────────────────

def test_i_short_tp_hit_cleanly_hand_computed() -> None:
    # Entry 100, stop 1%, TP 2% → SL=101, TP=98
    entry_ts = 1_000_000
    d = _decision(side="short", price=100.0, stop=0.01, take=0.02, ts=entry_ts)
    candles = [
        _candle(entry_ts + 60_000, 100.0, 100.3, 99.5, 99.6),
        _candle(entry_ts + 120_000, 99.6, 99.7, 97.5, 98.0),  # low≤98 → TP
    ]
    out = simulate_decision(d, candles, max_hold_ms=6 * 3600_000)
    assert out.exit_reason == EXIT_TP
    assert out.exit_price == pytest.approx(98.0)
    # pnl = (100-98)/100 = 0.02; R = 2.0
    assert out.r_multiple == pytest.approx(2.0)


def test_i_short_sl_hit_cleanly_r_equals_minus_one() -> None:
    entry_ts = 1_000_000
    d = _decision(side="short", price=100.0, stop=0.01, take=0.02, ts=entry_ts)
    candles = [_candle(entry_ts + 60_000, 100.0, 101.5, 99.8, 101.2)]
    out = simulate_decision(d, candles, max_hold_ms=6 * 3600_000)
    assert out.exit_reason == EXIT_SL
    assert out.exit_price == pytest.approx(101.0)
    assert out.r_multiple == pytest.approx(-1.0)


def test_i_short_conservative_both_sl_and_tp_resolves_as_sl() -> None:
    entry_ts = 1_000_000
    d = _decision(side="short", price=100.0, stop=0.01, take=0.02, ts=entry_ts)
    candles = [_candle(entry_ts + 60_000, 100.0, 102.0, 97.0, 99.0)]
    out = simulate_decision(d, candles, max_hold_ms=6 * 3600_000)
    assert out.exit_reason == EXIT_SL
    assert out.exit_price == pytest.approx(101.0)
    assert out.r_multiple == pytest.approx(-1.0)


def test_i_short_gap_through_sl_at_open_worse_than_minus_one_r() -> None:
    entry_ts = 1_000_000
    d = _decision(side="short", price=100.0, stop=0.01, take=0.02, ts=entry_ts)
    # Open 102 > SL 101 → gap fill at 102; R = (100-102)/100 / 0.01 = -2.0
    candles = [_candle(entry_ts + 60_000, 102.0, 102.5, 101.5, 102.1)]
    out = simulate_decision(d, candles, max_hold_ms=6 * 3600_000)
    assert out.exit_reason == EXIT_GAP_SL
    assert out.exit_price == pytest.approx(102.0)
    assert out.r_multiple == pytest.approx(-2.0)
    assert out.r_multiple < -1.0


# ── j. PF / expectancy_R on 6 crafted outcomes ───────────────────────────────

def test_j_pf_and_expectancy_r_on_six_mixed_outcomes_exact() -> None:
    """
    Crafted R multiples: +2, +2, -1, -1, -1, +1
    gross_profit R = 5; gross_loss R = 3; PF = 5/3
    expectancy_R = (2+2-1-1-1+1)/6 = 2/6 = 1/3
    """
    entry_ts = 1_000_000
    max_hold = 60 * 60_000
    specs = [
        # (side path description) → via candles
        ("tp", 0.02),   # +2R
        ("tp", 0.02),   # +2R
        ("sl", -0.01),  # -1R
        ("sl", -0.01),
        ("sl", -0.01),
        ("tp_half", 0.01),  # +1R via TP at 1%
    ]
    outcomes = []
    for i, (kind, _) in enumerate(specs):
        stop, take = 0.01, 0.02
        # Space entries 2 min apart so simulated positions never overlap —
        # the board's metrics now read the independent (non-overlapping) set.
        e = entry_ts + i * 120_000
        d = _decision(
            side="long",
            price=100.0,
            stop=stop,
            take=take if kind != "tp_half" else 0.01,
            ts=e,
            row_id=i + 1,
        )
        if kind == "tp":
            candles = [_candle(e + 60_000, 100.0, 103.0, 100.0, 102.5)]
        elif kind == "tp_half":
            candles = [_candle(e + 60_000, 100.0, 101.5, 100.0, 101.2)]
        else:
            candles = [_candle(e + 60_000, 100.0, 100.2, 98.5, 99.0)]
        outcomes.append(simulate_decision(d, candles, max_hold_ms=max_hold))

    board = aggregate_scoreboard(
        "TestStrat",
        outcomes,
        max_hold_ms=max_hold,
        candle_source="synthetic",
        n_decisions=6,
    )
    assert board.n_evaluated == 6
    assert board.wins == 3
    assert board.losses == 3
    assert board.profit_factor == pytest.approx(5.0 / 3.0)
    assert board.expectancy_r == pytest.approx(1.0 / 3.0)


# ── k. Recorder round-trip ───────────────────────────────────────────────────

def test_k_recorder_round_trip_enriched_and_legacy() -> None:
    path = Path(tempfile.gettempdir()) / f"shadow_rt_{uuid.uuid4().hex}.db"
    db = ResearchDatabase(path)
    try:
        rec = ShadowRecorder(db)
        enriched = ShadowDecision(
            symbol="ETH",
            strategy="CVDOrderFlow",
            variant="phase08_shadow",
            side="long",
            would_enter=True,
            reason="entry_signal",
            timestamp_ms=int(time.time() * 1000) - 120_000,
            market_snapshot=build_enriched_market_snapshot(
                price=3500.0,
                confidence=0.66,
                stop_loss_pct=0.015,
                take_profit_pct=0.03,
                size_pct=0.008,
                metadata={"atr_pct": 0.012},
            ),
        )
        legacy = ShadowDecision(
            symbol="ETH",
            strategy="CVDOrderFlow",
            variant="phase08_shadow",
            side="short",
            would_enter=True,
            reason="entry_signal",
            timestamp_ms=int(time.time() * 1000) - 60_000,
            market_snapshot={"price": 3490.0, "confidence": 0.55},
        )
        rec.record(enriched)
        rec.record(legacy)
        loaded = rec.load_decisions(strategy="CVDOrderFlow")
        assert len(loaded) == 2
        e = loaded[0]
        assert e.market_snapshot is not None
        assert e.market_snapshot["stop_loss_pct"] == pytest.approx(0.015)
        assert e.market_snapshot["take_profit_pct"] == pytest.approx(0.03)
        assert e.market_snapshot["size_pct"] == pytest.approx(0.008)
        assert e.market_snapshot["metadata"]["atr_pct"] == pytest.approx(0.012)
        # Round-trip snapshot JSON is byte-identical to what we would dump
        dumped = json.dumps(enriched.market_snapshot, sort_keys=True)
        reloaded = json.dumps(e.market_snapshot, sort_keys=True)
        assert dumped == reloaded

        leg = loaded[1]
        assert extract_bracket_params(leg.market_snapshot) is None
        assert leg.market_snapshot["price"] == pytest.approx(3490.0)
        # Old-format load never errors
        assert parse_market_snapshot(None) == {}
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


# ── l. Property-style invariant over seeded random paths ─────────────────────

def test_l_property_exit_never_on_wrong_side_of_sl_or_tp() -> None:
    rng = random.Random(42)
    entry = 100.0
    stop = 0.01
    take = 0.02
    sl_long, tp_long = entry * (1 - stop), entry * (1 + take)
    sl_short, tp_short = entry * (1 + stop), entry * (1 - take)

    for i in range(48):
        side = "long" if i % 2 == 0 else "short"
        # Random OHLC that may or may not touch levels
        mid = entry + rng.uniform(-0.03, 0.03) * entry
        wiggle = abs(rng.uniform(0.001, 0.04)) * entry
        o = mid + rng.uniform(-wiggle, wiggle)
        c = mid + rng.uniform(-wiggle, wiggle)
        h = max(o, c) + abs(rng.uniform(0, wiggle))
        l = min(o, c) - abs(rng.uniform(0, wiggle))  # noqa: E741
        candle = _candle(1_000_000 + 60_000, o, h, l, c)
        hit = resolve_candle_exit(
            side=side,
            entry=entry,
            stop_loss_pct=stop,
            take_profit_pct=take,
            candle=candle,
        )
        if hit is None:
            continue
        exit_px, reason = hit
        if side == "long":
            if reason in (EXIT_SL, EXIT_GAP_SL):
                # Loss exit must not be above the SL level (gap can be below)
                assert exit_px <= sl_long + 1e-12
            if reason in (EXIT_TP, EXIT_GAP_TP):
                assert exit_px >= tp_long - 1e-12
        else:
            if reason in (EXIT_SL, EXIT_GAP_SL):
                assert exit_px >= sl_short - 1e-12
            if reason in (EXIT_TP, EXIT_GAP_TP):
                assert exit_px <= tp_short + 1e-12


def test_max_hold_resolves_per_strategy_from_config() -> None:
    cfg = Config(
        {
            "strategy": {
                "orderbook_scalper": {"max_hold_seconds": 300},
                "cvd_orderflow": {"max_hold_hours": 6},
                "checklist_meta": {"max_hold_hours": 6},
                "funding_arbitrage": {"max_hold_hours": 8},
                "funding_momentum": {"max_hold_hours": 12},
                "spot_perp_carry": {"max_hold_hours": 24},
            }
        }
    )
    assert resolve_max_hold_ms("OrderBookScalper", cfg) == 300_000
    assert resolve_max_hold_ms("CVDOrderFlow", cfg) == 6 * 3_600_000
    assert resolve_max_hold_ms("ChecklistMeta", cfg) == 6 * 3_600_000
    assert resolve_max_hold_ms("FundingArbitrage", cfg) == 8 * 3_600_000
    assert resolve_max_hold_ms("FundingMomentum", cfg) == 12 * 3_600_000
    assert resolve_max_hold_ms("SpotPerpCarry", cfg) == 24 * 3_600_000


def test_evaluate_batch_with_injected_candle_loader() -> None:
    entry_ts = 5_000_000
    d_ok = _decision(side="long", price=100.0, stop=0.01, take=0.02, ts=entry_ts, strategy="OBS")
    # Non-overlapping (entry >= prior exit ~+60s) so it still reaches
    # simulation and surfaces the missing-bracket skip.
    d_old = _decision(
        include_bracket=False, ts=entry_ts + 120_000, strategy="OBS", row_id=2
    )

    def loader(symbol: str, ts: int, max_hold: int):
        return (
            [_candle(ts + 60_000, 100.0, 103.0, 100.0, 102.5)],
            "synthetic",
        )

    boards = evaluate_shadow_decisions(
        [d_ok, d_old],
        config=Config({"strategy": {"orderbook_scalper": {"max_hold_seconds": 300}}}),
        candle_loader=loader,
    )
    # Strategy name is OBS — max_hold falls back to default 6h
    from src.research.shadow_outcome_evaluator import scoreboard_key

    board = boards[scoreboard_key("OBS", "phase08_shadow")]
    assert board.n_evaluated == 1
    assert board.n_skipped == 1
    assert board.skip_reasons[SKIP_MISSING_BRACKET] == 1
    assert board.wins == 1


# ── Engine enrichment + exception isolation ──────────────────────────────────

def test_engine_shadow_records_enriched_fields_and_swallows_recorder_errors() -> None:
    from src.core.engine import TradingEngine
    from src.core.execution import ExecutionEngine
    from src.core.risk_manager import RiskManager
    from src.data.database import Database
    from src.exchanges.hyperliquid_ws import DataBus

    class _StubStrategy:
        name = "StubShadow"

        def __init__(self) -> None:
            self._shadow_instance = True

        def on_data(self, event: MarketEvent) -> Optional[Signal]:
            return Signal(
                strategy=self.name,
                symbol=event.symbol,
                side="long",
                confidence=0.8,
                size_pct=0.01,
                stop_loss_pct=0.012,
                take_profit_pct=0.024,
                metadata={"unit": "test"},
            )

    class _BoomRecorder:
        def __init__(self) -> None:
            self.calls = 0
            self.last = None

        def record(self, decision: ShadowDecision) -> None:
            self.calls += 1
            self.last = decision
            raise RuntimeError("recorder boom")

    class _CaptureRecorder:
        def __init__(self) -> None:
            self.last = None

        def record(self, decision: ShadowDecision) -> None:
            self.last = decision

    cfg = Config(
        {
            "symbols": ["BTC"],
            "strategy": {"cooldown": {"base_minutes": 30, "max_minutes": 120}},
            "risk": {"max_position_size_pct": 5.0, "leverage_max": 5.0},
        }
    )
    db = Database(":memory:")
    risk = RiskManager(cfg, db)
    bus = DataBus()
    executor = ExecutionEngine(cfg, db, "paper")
    engine = TradingEngine(cfg, db, bus, [], risk, executor, shadow_strategies=[_StubStrategy()])

    # Enrichment fields present
    capture = _CaptureRecorder()
    engine._shadow_recorder = capture  # type: ignore[assignment]
    event = MarketEvent(
        symbol="BTC",
        timestamp_ms=9_000_000,
        price=50_000.0,
    )
    engine._evaluate_shadow_strategies(event, "BTC")
    assert capture.last is not None
    snap = capture.last.market_snapshot or {}
    assert snap["stop_loss_pct"] == pytest.approx(0.012)
    assert snap["take_profit_pct"] == pytest.approx(0.024)
    assert snap["size_pct"] == pytest.approx(0.01)
    assert snap["metadata"]["unit"] == "test"
    assert snap["price"] == pytest.approx(50_000.0)

    # Recorder exception must not propagate
    boom = _BoomRecorder()
    engine._shadow_recorder = boom  # type: ignore[assignment]
    engine._evaluate_shadow_strategies(event, "BTC")
    assert boom.calls == 1  # was invoked, error swallowed


def test_e_evaluator_separates_router_blocked_from_shadow_hand_computed() -> None:
    """Same strategy, two variants → two scoreboards; router_blocked R hand-checked."""
    from src.research.shadow_outcome_evaluator import (
        VARIANT_PHASE08_SHADOW,
        VARIANT_ROUTER_BLOCKED,
        scoreboard_key,
    )

    entry_ts = 8_000_000
    shadow = ShadowDecision(
        symbol="BTC",
        strategy="VWAPDeviation",
        variant=VARIANT_PHASE08_SHADOW,
        side="long",
        would_enter=True,
        reason="entry_signal",
        timestamp_ms=entry_ts,
        market_snapshot=build_enriched_market_snapshot(
            price=100.0, confidence=0.7, stop_loss_pct=0.01,
            take_profit_pct=0.02, size_pct=0.01,
        ),
        row_id=1,
    )
    blocked = ShadowDecision(
        symbol="BTC",
        strategy="VWAPDeviation",
        variant=VARIANT_ROUTER_BLOCKED,
        side="long",
        would_enter=True,
        reason="router_blocked:expansion",
        timestamp_ms=entry_ts + 1,
        market_snapshot=build_enriched_market_snapshot(
            price=100.0, confidence=0.9, stop_loss_pct=0.01,
            take_profit_pct=0.02, size_pct=0.01,
            metadata={"router_regime": "expansion", "router_adx": 22.0},
        ),
        row_id=2,
    )

    def loader(symbol: str, ts: int, max_hold: int):
        # TP hit at 102 → +2R for both
        return (
            [_candle(ts + 60_000, 100.0, 103.0, 100.0, 102.5)],
            "synthetic",
        )

    boards = evaluate_shadow_decisions(
        [shadow, blocked],
        config=Config({"strategy": {"vwap_deviation": {"max_hold_hours": 4}}}),
        candle_loader=loader,
    )
    k_shadow = scoreboard_key("VWAPDeviation", VARIANT_PHASE08_SHADOW)
    k_blocked = scoreboard_key("VWAPDeviation", VARIANT_ROUTER_BLOCKED)
    assert k_shadow in boards and k_blocked in boards
    assert k_shadow != k_blocked
    assert boards[k_shadow].n_evaluated == 1
    assert boards[k_blocked].n_evaluated == 1
    assert boards[k_blocked].variant == VARIANT_ROUTER_BLOCKED
    assert boards[k_blocked].wins == 1
    # Hand-computed: exit 102, entry 100, stop 1% → R = 2.0
    assert boards[k_blocked].outcomes[0].r_multiple == pytest.approx(2.0)
    assert boards[k_blocked].expectancy_r == pytest.approx(2.0)
    assert "counterfactual" in boards[k_blocked].disclaimer.lower()
    table = format_scoreboard_table(boards)
    assert "router_blocked" in table
    assert "counterfactual" in table.lower()


# ── maker-entry variant (research counterfactual) ────────────────────────────

from src.research.shadow_outcome_evaluator import (  # noqa: E402
    SKIP_MAKER_NO_FILL,
    VARIANT_PHASE08_SHADOW_MAKER,
    resolve_maker_entry_cost_model,
    scoreboard_key,
    simulate_decision_maker,
)


def test_maker_long_fill_at_limit_then_tp() -> None:
    # Limit at 100. Candle 1 dips to 99.5 (fills at 100), candle 3 hits 102 TP.
    entry_ts = 1_000_000
    d = _decision(side="long", price=100.0, stop=0.01, take=0.02, ts=entry_ts)
    candles = [
        _candle(entry_ts + 60_000, 100.5, 100.8, 99.5, 100.1),   # low<=100 → fill@100
        _candle(entry_ts + 120_000, 100.1, 100.9, 99.9, 100.6),
        _candle(entry_ts + 180_000, 100.6, 102.3, 100.4, 102.1), # high>=102 → TP
    ]
    out = simulate_decision_maker(
        d, candles, max_hold_ms=6 * 3600_000, maker_entry_window_ms=300_000
    )
    assert out.evaluated is True
    assert out.entry_price == pytest.approx(100.0)
    assert out.exit_reason == EXIT_TP
    assert out.exit_price == pytest.approx(102.0)
    assert out.entry_ts_ms == entry_ts + 60_000  # position starts at fill
    assert out.hold_minutes == pytest.approx(2.0)


def test_maker_no_fill_when_level_never_touched() -> None:
    entry_ts = 1_000_000
    d = _decision(side="long", price=100.0, ts=entry_ts)
    candles = [
        _candle(entry_ts + 60_000, 100.3, 100.9, 100.2, 100.5),  # low>100 no fill
        _candle(entry_ts + 120_000, 100.5, 101.0, 100.4, 100.8),
    ]
    out = simulate_decision_maker(
        d, candles, max_hold_ms=6 * 3600_000, maker_entry_window_ms=120_000
    )
    assert out.evaluated is False
    assert out.skip_reason == SKIP_MAKER_NO_FILL


def test_maker_window_expires_before_touch() -> None:
    # Touch arrives on candle 3 but window only covers candle 1.
    entry_ts = 1_000_000
    d = _decision(side="long", price=100.0, ts=entry_ts)
    candles = [
        _candle(entry_ts + 60_000, 100.3, 100.9, 100.2, 100.5),
        _candle(entry_ts + 120_000, 100.5, 100.9, 100.1, 100.6),
        _candle(entry_ts + 180_000, 100.6, 100.7, 99.0, 99.5),  # dip arrives too late
    ]
    out = simulate_decision_maker(
        d, candles, max_hold_ms=6 * 3600_000, maker_entry_window_ms=60_000
    )
    assert out.evaluated is False
    assert out.skip_reason == SKIP_MAKER_NO_FILL


def test_maker_gap_through_fills_at_open() -> None:
    # Limit buy at 100; candle opens at 98 (through the level) → fill at
    # open=98, so SL moves to 98*0.99=97.02 — next candle dips to 96.9 → SL.
    entry_ts = 1_000_000
    d = _decision(side="long", price=100.0, stop=0.01, take=0.02, ts=entry_ts)
    candles = [
        _candle(entry_ts + 60_000, 98.0, 99.0, 97.5, 98.8),   # gap fill @98
        _candle(entry_ts + 120_000, 98.8, 99.0, 96.9, 97.1),  # low 96.9 < 97.02
    ]
    out = simulate_decision_maker(
        d, candles, max_hold_ms=6 * 3600_000, maker_entry_window_ms=300_000
    )
    assert out.evaluated is True
    assert out.entry_price == pytest.approx(98.0)
    assert out.exit_reason == "stop_loss"
    assert out.exit_price == pytest.approx(97.02)
    assert out.r_multiple == pytest.approx(-1.0)


def test_maker_short_fill_and_sl() -> None:
    # Limit sell at 100. Candle touches high 100.2 → fill 100; next candle
    # rises to 101.1 > SL(101) → SL.
    entry_ts = 1_000_000
    d = _decision(side="short", price=100.0, stop=0.01, take=0.02, ts=entry_ts)
    candles = [
        _candle(entry_ts + 60_000, 99.5, 100.2, 99.3, 99.9),  # high>=100 → fill
        _candle(entry_ts + 120_000, 99.9, 101.1, 99.8, 100.9), # high>=101 → SL
    ]
    out = simulate_decision_maker(
        d, candles, max_hold_ms=6 * 3600_000, maker_entry_window_ms=300_000
    )
    assert out.evaluated is True
    assert out.entry_price == pytest.approx(100.0)
    assert out.exit_price == pytest.approx(101.0)
    assert out.exit_reason == "stop_loss"
    assert out.r_multiple == pytest.approx(-1.0)


def test_maker_cost_model_fees_and_zero_entry_slip() -> None:
    cfg = Config({
        "risk": {"taker_fee_pct": 0.045, "paper_slippage_pct": 0.02},
        "execution": {"maker_orders": {"maker_fee_pct": 0.015}},
    })
    m = resolve_maker_entry_cost_model(cfg)
    assert m.entry_fee_frac == pytest.approx(0.00015)   # 0.015%
    assert m.exit_fee_frac == pytest.approx(0.00045)    # 0.045% taker exit
    assert m.entry_slip_frac == pytest.approx(0.0)
    assert m.exit_slip_frac == pytest.approx(0.0002)    # taker exit slip
    # round trip 0.06% vs taker/taker 0.09% + 0.02% less entry slip
    assert m.round_trip_fee_frac == pytest.approx(0.0006)


def test_maker_variant_board_emitted_by_evaluate() -> None:
    entry_ts = 1_000_000
    d = _decision(side="long", price=100.0, ts=entry_ts, strategy="TestStrat")

    def loader(symbol: str, ts: int, max_hold: int):
        return (
            [_candle(ts + 60_000, 100.5, 103.0, 99.5, 102.5)],  # fill + TP
            "synthetic",
        )

    boards = evaluate_shadow_decisions(
        [d],
        config=Config({
            "strategy": {"test_strat": {"max_hold_hours": 4}},
            # widen the live 30s maker window so the +60s fill candle is in range
            "execution": {"maker_orders": {"timeout_ms": 300_000}},
        }),
        candle_loader=loader,
    )
    k_maker = scoreboard_key("TestStrat", VARIANT_PHASE08_SHADOW_MAKER)
    assert k_maker in boards
    assert boards[k_maker].n_evaluated == 1
    assert boards[k_maker].wins == 1
    assert "entry=maker" in boards[k_maker].cost_model_label


def test_maker_variant_disabled() -> None:
    entry_ts = 1_000_000
    d = _decision(side="long", price=100.0, ts=entry_ts, strategy="TestStrat")

    def loader(symbol: str, ts: int, max_hold: int):
        return ([_candle(ts + 60_000, 100.5, 103.0, 99.5, 102.5)], "synthetic")

    boards = evaluate_shadow_decisions(
        [d],
        config=Config({"strategy": {"test_strat": {"max_hold_hours": 4}}}),
        candle_loader=loader,
        include_maker_variant=False,
    )
    assert scoreboard_key("TestStrat", VARIANT_PHASE08_SHADOW_MAKER) not in boards


# ── l. independent-outcomes dedup (one open position per symbol) ─────────────

def _outcome(
    *,
    symbol: str = "BTC",
    entry: int,
    exit_: int,
    r: float = 1.0,
    evaluated: bool = True,
) -> "SimulatedOutcome":
    from src.research.shadow_outcome_evaluator import SimulatedOutcome

    return SimulatedOutcome(
        decision_id=None,
        symbol=symbol,
        strategy="TestStrat",
        side="long",
        entry_price=100.0,
        entry_ts_ms=entry,
        exit_price=101.0,
        exit_ts_ms=exit_,
        exit_reason=EXIT_TP,
        stop_loss_pct=0.01,
        take_profit_pct=0.02,
        size_pct=0.01,
        pnl_pct=r * 0.01,
        r_multiple=r,
        hold_minutes=(exit_ - entry) / 60_000.0,
        evaluated=evaluated,
        skip_reason=None if evaluated else "no_candles",
        net_r_multiple=r,
        net_pnl_pct=r * 0.01,
        cost_model_label="synthetic",
    )


def test_l_overlapping_same_symbol_collapse_to_one_slot() -> None:
    """TopTraderFlow-style re-emission: 5 overlapping BTC decisions count once."""
    outs = [
        _outcome(entry=0, exit_=100),
        _outcome(entry=10, exit_=110),
        _outcome(entry=50, exit_=200),
        _outcome(entry=90, exit_=300),
        _outcome(entry=99, exit_=400),
    ]
    kept = independent_outcomes(outs)
    assert kept == [outs[0]]
    board = aggregate_scoreboard(
        "TestStrat", outs, max_hold_ms=10_000,
        candle_source="synthetic", n_decisions=5,
    )
    assert board.n_evaluated == 5
    assert board.n_independent == 1
    assert board.n_overlapped == 4


def test_l_non_overlapping_keeps_everything() -> None:
    outs = [_outcome(entry=i * 100, exit_=i * 100 + 50) for i in range(4)]
    assert independent_outcomes(outs) == outs
    board = aggregate_scoreboard(
        "TestStrat", outs, max_hold_ms=10_000,
        candle_source="synthetic", n_decisions=4,
    )
    assert board.n_independent == board.n_evaluated == 4


def test_l_overlap_is_per_symbol_not_global() -> None:
    outs = [
        _outcome(symbol="BTC", entry=0, exit_=500),
        _outcome(symbol="ETH", entry=10, exit_=600),   # overlaps BTC slot only
        _outcome(symbol="BTC", entry=100, exit_=700),  # dropped (BTC busy)
        _outcome(symbol="ETH", entry=700, exit_=800),  # kept (ETH free at 600<700)
    ]
    kept = independent_outcomes(outs)
    assert kept == [outs[0], outs[1], outs[3]]


def test_l_unevaluated_does_not_hold_the_slot() -> None:
    outs = [
        _outcome(entry=0, exit_=0, evaluated=False),   # no exit -> no slot
        _outcome(entry=10, exit_=100),
        _outcome(entry=50, exit_=150),                 # dropped (BTC busy)
    ]
    kept = independent_outcomes(outs)
    assert kept == [outs[1]]


def test_l_board_metrics_computed_on_independent_set() -> None:
    """Stats read the kept set: 2 kept (+2R, -1R) of 3 evaluated."""
    outs = [
        _outcome(entry=0, exit_=100, r=2.0),
        _outcome(entry=10, exit_=200, r=-5.0),          # dropped (overlap)
        _outcome(entry=150, exit_=250, r=-1.0),
    ]
    board = aggregate_scoreboard(
        "TestStrat", outs, max_hold_ms=10_000,
        candle_source="synthetic", n_decisions=3,
    )
    assert board.n_independent == 2
    assert board.wins == 1 and board.losses == 1
    assert board.profit_factor == pytest.approx(2.0)    # +2 / -1
    assert board.expectancy_r == pytest.approx(0.5)     # (2 - 1) / 2
    d = board.to_dict()
    assert d["n_independent"] == 2 and d["n_overlapped"] == 1


def test_l_empty_board_has_zero_independent() -> None:
    board = aggregate_scoreboard(
        "TestStrat", [], max_hold_ms=10_000,
        candle_source="synthetic", n_decisions=0,
    )
    assert board.n_independent == 0
    assert board.independent_outcome_rows == []


# ── m. preregistered confirmation seal (no peeking) ──────────────────────────

PREREG_CUTOFF_MS = 1791490656000  # commit a70b3cb — PREREGISTER_VWAP_IV_GATE


def _vwap_iv_decision(ts: int, row_id: int, side: str = "long") -> ShadowDecision:
    snap = build_enriched_market_snapshot(
        price=100.0,
        confidence=0.7,
        stop_loss_pct=0.01,
        take_profit_pct=0.02,
        size_pct=0.01,
        metadata={"iv_class": "low_iv"},
    )
    return ShadowDecision(
        symbol="BTC",
        strategy="VWAPDeviation",
        variant="iv_gate_shadow",
        side=side,
        would_enter=True,
        reason="iv_gate:low_iv",
        timestamp_ms=ts,
        market_snapshot=snap,
        row_id=row_id,
    )


def _tp_loader(symbol: str, ts: int, max_hold: int):
    return ([_candle(ts + 60_000, 100.0, 103.0, 100.0, 102.5)], "synthetic")


def test_m_confirm_board_sealed_until_target() -> None:
    """Post-cutoff VWAP iv_gate rows form a sealed board: counts only."""
    decisions = [
        _vwap_iv_decision(PREREG_CUTOFF_MS + 1 + i * 3_600_000, i + 1)
        for i in range(5)
    ]
    boards = evaluate_shadow_decisions(
        decisions, config=Config({}), candle_loader=_tp_loader,
        include_maker_variant=False,
    )
    confirm = boards["VWAPDeviation::iv_gate_shadow#confirm"]
    assert confirm.sealed is True
    assert confirm.n_independent == 5
    assert confirm.confirmation_min_indep == 60
    assert confirm.confirmation_cutoff_ms == PREREG_CUTOFF_MS
    # No peeking: metrics were never computed
    assert confirm.net_profit_factor == 0.0
    assert confirm.win_rate == 0.0
    assert confirm.wins == 0
    # no discovery board — all rows were post-cutoff
    assert "VWAPDeviation::iv_gate_shadow" not in boards
    # and no maker board for a confirmation group
    assert "VWAPDeviation::phase08_shadow_maker" not in boards


def test_m_cutoff_partitions_discovery_from_confirmation() -> None:
    decisions = [
        _vwap_iv_decision(PREREG_CUTOFF_MS - 10_000, 1),   # discovery (n=30 era)
        _vwap_iv_decision(PREREG_CUTOFF_MS + 10_000, 2),   # confirmation
    ]
    boards = evaluate_shadow_decisions(
        decisions, config=Config({}), candle_loader=_tp_loader,
        include_maker_variant=False,
    )
    disc = boards["VWAPDeviation::iv_gate_shadow"]
    conf = boards["VWAPDeviation::iv_gate_shadow#confirm"]
    assert disc.sealed is False
    assert disc.n_independent == 1
    assert disc.net_profit_factor != 0.0        # discovery metrics visible
    assert conf.sealed is True
    assert conf.n_independent == 1


def test_m_seal_lifts_at_indep_target() -> None:
    outs = [_outcome(entry=i * 200, exit_=i * 200 + 100, r=1.0) for i in range(61)]
    board = aggregate_scoreboard(
        "VWAPDeviation",
        outs,
        max_hold_ms=1_000,
        candle_source="synthetic",
        n_decisions=61,
        variant="iv_gate_shadow#confirm",
        sealed_min_indep=60,
        confirmation_cutoff_ms=PREREG_CUTOFF_MS,
    )
    assert board.sealed is False
    assert board.n_independent == 61
    assert board.profit_factor > 0
    assert board.wins == 61


# ── n. read-only evaluation paths (no DDL against a chmod-444 DB) ────────────


def _build_fixture_research_db(db_path: Path, ts0: int) -> None:
    """Writer-side fixture: one shadow decision + candles that hit TP."""
    db = ResearchDatabase(db_path)
    rec = ShadowRecorder(db)
    snap = build_enriched_market_snapshot(
        price=100.0,
        confidence=0.7,
        stop_loss_pct=0.01,
        take_profit_pct=0.02,
        size_pct=0.01,
    )
    rec.record(
        ShadowDecision(
            symbol="BTC",
            strategy="VWAPDeviation",
            variant="phase08_shadow",
            side="long",
            would_enter=True,
            reason="fixture",
            timestamp_ms=ts0,
            market_snapshot=snap,
        )
    )
    conn = db._conn()
    for i in range(1, 4):
        conn.execute(
            "INSERT INTO candles_1m "
            "(symbol, timestamp_ms, open, high, low, close, volume, "
            " funding_rate, oi_total, oi_delta, buy_volume, sell_volume, "
            " trade_count, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, 0.0, 0.0, 0.0, 0, ?)",
            (
                "BTC",
                ts0 + i * 60_000,
                100.0,
                103.0,
                100.0,
                102.5,
                1.0,
                "hl_ws_1m_tape_agg",
            ),
        )
    conn.commit()
    db.close()


def test_n_dry_run_evaluation_on_readonly_db(tmp_path) -> None:
    """run_evaluation without --persist must not touch a chmod-444 DB."""
    from src.research.shadow_outcome_evaluator import run_evaluation

    db_path = tmp_path / "research.db"
    _build_fixture_research_db(db_path, ts0=1_760_000_000_000)
    os.chmod(db_path, 0o444)
    try:
        import hashlib

        before = hashlib.sha256(db_path.read_bytes()).hexdigest()
        summary = run_evaluation(
            research_db_path=db_path,
            live_db_path=None,
            persist=False,
        )
        after = hashlib.sha256(db_path.read_bytes()).hexdigest()
        assert before == after
        assert summary["n_decisions_loaded"] == 1
        board = summary["strategies"]["VWAPDeviation::phase08_shadow"]
        assert board["n_independent"] == 1
        assert board["net_profit_factor"] > 1.0
    finally:
        os.chmod(db_path, 0o644)


def test_n_reader_wrappers_skip_ddl_on_ro_handle(tmp_path) -> None:
    """ShadowRecorder/TopTraderStore over a read-only DB never run DDL.

    A mode=ro connection raises on CREATE TABLE — if __init__ still ran its
    schema ensure, opening the store would explode here.
    """
    from src.research.top_trader_store import TopTraderStore

    db_path = tmp_path / "research.db"
    _build_fixture_research_db(db_path, ts0=1_760_000_000_000)
    db = ResearchDatabase(db_path, read_only=True)
    rec = ShadowRecorder(db)
    assert rec._read_only is True
    assert len(rec.load_decisions(window_ms=None)) == 1
    store = TopTraderStore(db)
    assert store._read_only is True
    db.close()


# ── o. cross-symbol effective n (n_clustered) ────────────────────────────────


def test_o_overlapping_windows_across_symbols_merge() -> None:
    outs = [
        _outcome(symbol="BTC", entry=0, exit_=100, r=1.0),
        _outcome(symbol="ETH", entry=50, exit_=150, r=1.0),
    ]
    assert clustered_episode_count(outs) == 1


def test_o_disjoint_windows_across_symbols_do_not_merge() -> None:
    outs = [
        _outcome(symbol="BTC", entry=0, exit_=100, r=1.0),
        _outcome(symbol="ETH", entry=200, exit_=300, r=1.0),
    ]
    assert clustered_episode_count(outs) == 2


def test_o_transitive_overlap_is_one_cluster() -> None:
    outs = [
        _outcome(symbol="BTC", entry=0, exit_=100, r=1.0),
        _outcome(symbol="ETH", entry=80, exit_=180, r=1.0),
        _outcome(symbol="SOL", entry=150, exit_=250, r=1.0),
    ]
    # BTC∩ETH and ETH∩SOL overlap; BTC∩SOL do not — one merged cluster.
    assert clustered_episode_count(outs) == 1


def test_o_boundary_touch_does_not_overlap() -> None:
    # Same convention as independent_outcomes: entry == previous exit is a
    # NEW episode (zero shared time).
    outs = [
        _outcome(symbol="BTC", entry=0, exit_=100, r=1.0),
        _outcome(symbol="ETH", entry=100, exit_=200, r=1.0),
    ]
    assert clustered_episode_count(outs) == 2


def test_o_board_carries_n_clustered_alongside_n_independent() -> None:
    # Two symbols trading simultaneously: independent per-symbol → 2,
    # cross-symbol merged episodes → 1. Gates keep reading n_independent.
    outs = [
        _outcome(symbol="BTC", entry=0, exit_=100, r=1.0),
        _outcome(symbol="ETH", entry=50, exit_=150, r=-1.0),
    ]
    board = aggregate_scoreboard(
        "TestStrat",
        outs,
        max_hold_ms=1_000,
        candle_source="synthetic",
        n_decisions=2,
    )
    assert board.n_independent == 2
    assert board.n_clustered == 1
    assert board.to_dict()["n_clustered"] == 1
    # skipped/non-evaluated outcomes never form clusters
    outs2 = outs + [
        _outcome(symbol="SOL", entry=10, exit_=90, r=1.0, evaluated=False)
    ]
    assert clustered_episode_count(outs2) == 1


def _vwap_iv_decision_regime(ts: int, row_id: int, regime: Optional[str]) -> ShadowDecision:
    d = _vwap_iv_decision(ts, row_id)
    snap = dict(d.market_snapshot or {})
    meta = dict(snap.get("metadata") or {})
    meta["router_regime"] = regime
    snap["metadata"] = meta
    return dataclasses.replace(d, market_snapshot=snap)


def test_n_confirm_excludes_fallback_promoted_rows_by_flag() -> None:
    """Post-cutoff VWAP rows stamped with an ineligible router_regime — or
    flagged fallback_promoted — are excluded from the sealed #confirm board.
    Rows are never deleted or simulated; the count is surfaced."""
    good = _vwap_iv_decision_regime(PREREG_CUTOFF_MS + 3_600_000, 1, "low_vol")
    bad_regime = _vwap_iv_decision_regime(PREREG_CUTOFF_MS + 7_200_000, 2, "expansion")
    bad_trend = _vwap_iv_decision_regime(PREREG_CUTOFF_MS + 10_800_000, 3, "trend")
    flagged = _vwap_iv_decision(PREREG_CUTOFF_MS + 14_400_000, 4)
    snap = dict(flagged.market_snapshot or {})
    meta = dict(snap.get("metadata") or {})
    meta["fallback_promoted"] = True
    snap["metadata"] = meta
    flagged = dataclasses.replace(flagged, market_snapshot=snap)

    excluded: Dict[str, int] = {}
    boards = evaluate_shadow_decisions(
        [good, bad_regime, bad_trend, flagged],
        config=Config({}), candle_loader=_tp_loader,
        include_maker_variant=False, excluded_counts=excluded,
    )
    key = "VWAPDeviation::iv_gate_shadow#confirm"
    confirm = boards[key]
    assert confirm.n_independent == 1          # only the regime-eligible row
    assert confirm.sealed is True
    assert confirm.n_regime_excluded == 3
    assert excluded == {key: 3}
    # Legacy rows without router_regime (pre-stamp) still count —
    # retroactive detection is impossible without the stamp.
    legacy = _vwap_iv_decision(PREREG_CUTOFF_MS + 18_000_000, 5)
    boards2 = evaluate_shadow_decisions(
        [legacy], config=Config({}), candle_loader=_tp_loader,
        include_maker_variant=False,
    )
    assert boards2[key].n_independent == 1


# ── Regression snapshot: unsealed boards ───────────────────────────────────────
# If a future evaluator change alters any of these numbers, this test fails —
# that is the point: board semantics are evidence, changes must be deliberate.
def test_unsealed_board_snapshot_is_stable() -> None:
    """Frozen expected values for a deterministic 4-decision fixture.

    Fixture: 3 qualifying entries (TP win, SL loss, timeout) + 1 decision
    overlapped by the timeout window (dedup => n_skipped). Boards are
    unsealed (no preregistration), so to_dict emits independent_outcomes.
    """
    H = 3_600_000
    base = 1_000_000
    decisions = [
        _decision(ts=base, row_id=1, strategy="SnapStrat"),
        _decision(ts=base + 2 * H, row_id=2, strategy="SnapStrat"),
        _decision(ts=base + 4 * H, row_id=3, strategy="SnapStrat"),
        _decision(ts=base + 4 * H + 60_000, row_id=4, strategy="SnapStrat"),
    ]

    def loader(symbol, ts, max_hold):
        if ts == base:
            return [_candle(ts + 60_000, 100.0, 103.0, 99.5, 102.5)], "synthetic"
        if ts == base + 2 * H:
            return [_candle(ts + 60_000, 100.0, 100.5, 98.5, 98.8)], "synthetic"
        return [
            _candle(ts + i * 60_000, 100.0, 100.4, 99.6, 100.1)
            for i in range(1, 400)
        ], "synthetic"

    boards = evaluate_shadow_decisions(
        decisions, config=Config({}), candle_loader=loader,
    )

    main = boards["SnapStrat::phase08_shadow"].to_dict()
    assert main["n_decisions"] == 4
    assert main["n_evaluated"] == 3
    assert main["n_independent"] == 3
    assert main["n_clustered"] == 3
    assert main["n_skipped"] == 1
    assert (main["wins"], main["losses"], main["timeouts"]) == (2, 1, 1)
    assert main["win_rate"] == pytest.approx(2 / 3)
    assert main["profit_factor"] == pytest.approx(2.0999999999999943)
    assert main["net_profit_factor"] == pytest.approx(1.6120689655172336)
    assert main["net_expectancy_r"] == pytest.approx(0.2366666666666647)
    assert main["expectancy_r"] == pytest.approx(0.36666666666666475)
    assert main.get("sealed") in (None, False)
    # Compact persisted rows — the dashboard bootstrap CI consumes these.
    assert main["independent_outcomes"] == [
        [1_000_000, 1_060_000, "BTC", 0.0187, 1.87],
        [8_200_000, 8_260_000, "BTC", -0.0113, -1.13],
        [15_400_000, 37_000_000, "BTC", -0.0003, -0.03],
    ]

    maker = boards["SnapStrat::phase08_shadow_maker"].to_dict()
    assert maker["n_decisions"] == 4
    assert maker["n_evaluated"] == 0
    assert maker["n_independent"] == 0
    assert maker["independent_outcomes"] == []
