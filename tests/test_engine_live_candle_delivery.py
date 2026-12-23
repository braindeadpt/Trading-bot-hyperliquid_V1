"""Closed 1h candles must reach LiquidationCatcher live, exactly once."""

from __future__ import annotations

import time
from collections import defaultdict
from typing import Any, List
from unittest.mock import MagicMock

import pytest

from src.core.engine import TradingEngine
from src.data.candle_builder import Candle as LiveCandle
from src.data.database import Candle as DBCandle
from src.strategies.base import MarketEvent
from src.strategies.indicators import Candle
from src.strategies.liquidation_catcher import LiquidationCatcher
from src.strategies.vwap_deviation import VWAPDeviation

pytestmark = [pytest.mark.unit, pytest.mark.integration_offline]

H = 3_600_000
T0 = 1_700_000 * H  # exact hour boundary


def _live(hour: int, close: float = 100.0, symbol: str = "BTC") -> LiveCandle:
    """Candle as CandleBuilder emits it: timestamp_ms = close time."""
    start = T0 + hour * H
    return LiveCandle(
        symbol=symbol, timeframe_s=3600, open_time_ms=start,
        close_time_ms=start + H - 1, open_price=close, high_price=close + 1,
        low_price=close - 1, close_price=close, volume=5.0,
    )


def _restored(ts: int, close: float = 100.0) -> Candle:
    return Candle(open=close, high=close + 1, low=close - 1, close=close,
                  volume=5.0, timestamp_ms=ts)


def _engine(execution: List[Any], shadow: List[Any]) -> TradingEngine:
    engine = TradingEngine.__new__(TradingEngine)
    engine._strategies = execution
    engine._shadow_strategies = shadow
    engine._latest_candles = defaultdict(dict)
    engine._db = MagicMock()
    engine._vol_circuit = MagicMock()
    engine._feed_silence_enabled = False
    engine._symbols = ["BTC"]
    return engine


def _buffer(strategy: Any) -> List[Any]:
    return list(strategy._get_state("BTC").candles_1h)


async def _publish(engine: TradingEngine, candle: LiveCandle, timeframe: int = 3600) -> None:
    await engine._make_candle_callback("BTC", timeframe)(candle)


async def test_execution_and_shadow_receive_each_candle_once() -> None:
    execution, shadow = LiquidationCatcher({}), LiquidationCatcher({})
    engine = _engine([execution], [shadow])
    for candle in (_live(0), _live(0), _live(1)):
        await _publish(engine, candle)
    for strategy in (execution, shadow):
        assert [c.timestamp_ms for c in _buffer(strategy)] == [T0 + H - 1, T0 + 2 * H - 1]


async def test_only_1h_candles_are_delivered() -> None:
    lc = LiquidationCatcher({})
    await _publish(_engine([], [lc]), _live(0), timeframe=60)
    assert _buffer(lc) == []


@pytest.mark.parametrize("restored_ts", [T0 + H - 1, T0])  # close-time and legacy open-time
async def test_restored_and_live_copy_of_same_hour_are_not_both_kept(restored_ts: int) -> None:
    lc = LiquidationCatcher({})
    engine = _engine([lc], [])
    engine._inject_candles("BTC", 3600, [_restored(restored_ts, 90.0)], [lc])
    lc._candle_memo(lc._get_state("BTC"), _buffer(lc))["atr_1h"] = 123.0
    await _publish(engine, _live(0, 100.0))
    assert [c.close for c in _buffer(lc)] == [100.0]
    # The replaced bar must invalidate the indicator memo.
    assert lc._candle_memo(lc._get_state("BTC"), _buffer(lc)) == {}


async def test_older_candle_does_not_break_ordering() -> None:
    lc = LiquidationCatcher({})
    engine = _engine([], [lc])
    await _publish(engine, _live(2))
    await _publish(engine, _live(1))
    assert [c.timestamp_ms for c in _buffer(lc)] == [T0 + 3 * H - 1]


async def test_vwap_deviation_is_not_fed_by_the_candle_callback() -> None:
    """Sealed sample: docs/ops/PREREGISTER_VWAP_IV_GATE_2026-10-08.md."""
    execution, shadow = VWAPDeviation({}), VWAPDeviation({})
    execution.on_candle = MagicMock()  # type: ignore[method-assign]
    shadow.on_candle = MagicMock()  # type: ignore[method-assign]
    await _publish(_engine([execution], [shadow]), _live(0))
    execution.on_candle.assert_not_called()
    shadow.on_candle.assert_not_called()


def test_vwap_deviation_already_receives_live_candles_through_on_data() -> None:
    vwap = VWAPDeviation({})
    for hour in (0, 0, 1):
        vwap.on_data(MarketEvent(symbol="BTC", price=100.0,
                                 timestamp_ms=T0 + (hour + 1) * H, candle_1h=_live(hour)))
    assert len(_buffer(vwap)) == 2


async def test_failing_strategy_does_not_block_others() -> None:
    broken, healthy = LiquidationCatcher({}), LiquidationCatcher({})
    broken.on_candle = MagicMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
    engine = _engine([broken], [healthy])
    await _publish(engine, _live(0))
    assert len(_buffer(healthy)) == 1
    engine._vol_circuit.update.assert_called_once()


async def test_boot_restore_gives_shadow_the_last_closed_candle() -> None:
    """Close-time rows: the bar that closed just before boot is never re-emitted live."""
    now = int(time.time() * 1000)
    last_closed, still_open = now - 60_000, now + 1_800_000
    rows = [
        DBCandle(symbol="BTC", timestamp_ms=ts, open=100.0, high=101.0,
                 low=99.0, close=100.0, volume=1.0)
        for ts in (last_closed - H, last_closed, still_open)
    ]
    lc, vwap = LiquidationCatcher({}), VWAPDeviation({})
    engine = _engine([], [lc, vwap])
    engine._db.get_candles.side_effect = (
        lambda symbol, tf, limit: rows if tf == "1h" else []
    )
    await engine._restore_candles_from_db()
    assert [c.timestamp_ms for c in _buffer(lc)] == [last_closed - H, last_closed]
    # VWAPDeviation's restore filter is unchanged (sealed sample).
    assert [c.timestamp_ms for c in _buffer(vwap)] == [last_closed - H]


def test_signals_carry_the_candle_feed_version() -> None:
    lc = LiquidationCatcher({"require_oi_decreasing": False})
    signal = lc.on_data(MarketEvent(
        symbol="BTC", price=100.0, timestamp_ms=T0,
        liquidation_notional_5m=10_000_000.0, liquidation_side_5m="long",
        liquidation_count_5m=50, liquidation_data_source="binance",
    ))
    assert signal is not None
    assert signal.metadata["candle_feed_version"] == 2
