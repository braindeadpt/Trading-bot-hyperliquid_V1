"""Accounting invariants of the backtest engine (fees, funding, equity curve).

Synthetic in-memory data only: no database, no network. Slippage is zero and
the taker fee is 0.045% per side so every figure can be checked by hand.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from src.backtest.engine import BacktestConfig, BacktestEngine
from src.data.database import Candle as DBCandle
from src.strategies.base import ExitSignal, MarketEvent, Position, Signal, Strategy

pytestmark = pytest.mark.unit

MIN = 60_000
HOUR = 3_600_000
DAY0 = 20_000 * 86_400_000  # a UTC midnight
CAPITAL = 10_000.0
FEE = 0.00045
BTC_PX = 50_000.0
ETH_PX = 2_000.0

Funding = Tuple[int, float, Optional[float]]


class _DB:
    def __init__(
        self,
        candles: Dict[str, List[Tuple[int, float]]],
        funding: Optional[Dict[str, List[Funding]]] = None,
    ) -> None:
        self._candles = candles
        self._funding = funding or {}

    def get_candles(self, symbol: str, tf: str, **_: Any) -> List[DBCandle]:
        if tf != "1m":
            return []
        return [
            DBCandle(
                symbol=symbol, timestamp_ms=ts, open=px, high=px, low=px,
                close=px, volume=1.0,
            )
            for ts, px in self._candles.get(symbol, [])
        ]

    def get_funding_history(self, symbol: str, **_: Any) -> List[Dict[str, Any]]:
        return [
            {"timestamp": ts, "current": cur, "predicted": pred}
            for ts, cur, pred in self._funding.get(symbol, [])
        ]

    def get_oi_history(self, symbol: str, **_: Any) -> List[Dict[str, Any]]:
        return []


class _Scripted(Strategy):
    """Enters/exits exactly at the scripted (symbol, timestamp) pairs."""

    def __init__(
        self,
        entries: Dict[Tuple[str, int], str],
        exits: Sequence[Tuple[str, int]] = (),
    ) -> None:
        self.entries = entries
        self.exits = set(exits)

    @property
    def name(self) -> str:
        return "Scripted"

    def on_data(self, event: MarketEvent) -> Optional[Signal]:
        side = self.entries.get((event.symbol, event.timestamp_ms))
        if side is None:
            return None
        # 1000 USD notional on 10k capital: 10000 * 0.001 / 0.01.
        return Signal(
            strategy=self.name, symbol=event.symbol, side=side, confidence=1.0,
            size_pct=0.001, stop_loss_pct=0.01,
        )

    def on_position(self, position: Position, event: MarketEvent) -> Optional[ExitSignal]:
        if (position.symbol, event.timestamp_ms) not in self.exits:
            return None
        return ExitSignal(
            strategy=self.name, symbol=position.symbol, side="close",
            confidence=1.0, reason="scripted_exit",
        )


def _flat(start: int, end: int, px: float) -> List[Tuple[int, float]]:
    return [(ts, px) for ts in range(start, end + 1, MIN)]


def _run(
    db: _DB,
    strategy: _Scripted,
    symbols: Sequence[str] = ("BTC",),
) -> Tuple[BacktestEngine, Dict[str, Any]]:
    cfg = BacktestConfig(
        initial_capital=CAPITAL,
        commission_pct=0.045,
        slippage_bps=0.0,
        paper_slippage_pct=0.0,
        use_risk_manager=False,
        use_external_feeds_replay=False,
        use_size_aware_slippage=False,
        warmup_15m_bars=0,
    )
    engine = BacktestEngine(db, strategy, cfg, symbols=list(symbols))  # type: ignore[arg-type]
    return engine, engine.run()


def _assert_invariant(result: Dict[str, Any]) -> None:
    total = sum(t["pnl_usd"] for t in result["trades"])
    assert result["capital"] - CAPITAL == pytest.approx(total, abs=1e-3)


def test_reference_round_trip_charges_entry_fee_once() -> None:
    entry, exit_ = DAY0 + 5 * MIN, DAY0 + 10 * MIN
    db = _DB({"BTC": _flat(DAY0, DAY0 + 15 * MIN, BTC_PX)})
    engine, res = _run(db, _Scripted({("BTC", entry): "long"}, [("BTC", exit_)]))

    (trade,) = res["trades"]
    assert trade["size"] == pytest.approx(0.02)
    assert trade["fees"] == pytest.approx(0.9)
    assert trade["pnl_usd"] == pytest.approx(-0.9)
    assert res["capital"] == pytest.approx(9999.10)
    assert engine._daily_pnl == pytest.approx(-0.9)
    _assert_invariant(res)


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("rate", [0.001, -0.001, 0.0])
def test_funding_on_own_symbol(side: str, rate: float) -> None:
    entry, exit_ = DAY0 + 30 * MIN, DAY0 + HOUR + 40 * MIN
    db = _DB(
        {"BTC": _flat(DAY0, exit_, BTC_PX)},
        # The aggregate differs on purpose: Hyperliquid's own rate wins, 0.0
        # included. Stored rates are 8h-equivalent, one eighth settles hourly.
        {"BTC": [(DAY0, 0.007, rate * 8)]},
    )
    engine, res = _run(db, _Scripted({("BTC", entry): side}, [("BTC", exit_)]))

    expected = (-1.0 if side == "long" else 1.0) * 1000.0 * rate
    (trade,) = res["trades"]
    assert trade["funding_paid"] == pytest.approx(expected)
    assert trade["pnl_usd"] == pytest.approx(-0.9 + expected)
    assert res["capital"] == pytest.approx(CAPITAL - 0.9 + expected)
    assert engine._daily_pnl == pytest.approx(-0.9 + expected)
    _assert_invariant(res)


def test_hourly_rate_is_an_eighth_and_prefers_hyperliquid() -> None:
    rate = BacktestEngine._hourly_funding_rate
    assert rate((0, 0.004, 0.0008)) == pytest.approx(0.0001)
    assert rate((0, 0.004, 0.0)) == 0.0
    assert rate((0, 0.0008, None)) == pytest.approx(0.0001)
    assert rate((0, 0.0008)) == pytest.approx(0.0001)
    assert rate((0, None, None)) is None
    assert rate(None) is None


def test_other_symbol_event_does_not_settle_funding() -> None:
    entry, exit_ = DAY0 + 30 * MIN, DAY0 + HOUR + 40 * MIN
    db = _DB(
        {
            "BTC": _flat(DAY0, exit_, BTC_PX),
            "ETH": _flat(DAY0, exit_, ETH_PX),
        },
        {"BTC": [(DAY0, 0.0, 0.0)], "ETH": [(DAY0, 0.01, 0.01)]},
    )
    # ETH first, so an ETH event is the first one to cross 01:00.
    _, res = _run(
        db,
        _Scripted({("BTC", entry): "long"}, [("BTC", exit_)]),
        symbols=("ETH", "BTC"),
    )
    (trade,) = res["trades"]
    assert trade["funding_paid"] == 0.0
    assert res["capital"] == pytest.approx(9999.10)


@pytest.mark.parametrize(
    ("exit_offset", "settlements"),
    [(59 * MIN, 0), (HOUR, 1), (HOUR + 10 * MIN, 1)],
)
def test_first_settlement_is_next_utc_hour(exit_offset: int, settlements: int) -> None:
    entry, exit_ = DAY0 + 30 * MIN, DAY0 + exit_offset
    db = _DB({"BTC": _flat(DAY0, exit_, BTC_PX)}, {"BTC": [(DAY0, 0.008, 0.008)]})
    _, res = _run(db, _Scripted({("BTC", entry): "long"}, [("BTC", exit_)]))
    assert res["trades"][0]["funding_paid"] == pytest.approx(-1.0 * settlements)


def test_each_boundary_settles_once_over_several_hours() -> None:
    entry, exit_ = DAY0 + 30 * MIN, DAY0 + 3 * HOUR + 10 * MIN
    db = _DB({"BTC": _flat(DAY0, exit_, BTC_PX)}, {"BTC": [(DAY0, 0.008, 0.008)]})
    _, res = _run(db, _Scripted({("BTC", entry): "long"}, [("BTC", exit_)]))
    assert res["trades"][0]["funding_paid"] == pytest.approx(-3.0)
    _assert_invariant(res)


def test_boundaries_crossed_between_bars_use_rate_known_at_each_boundary() -> None:
    entry, late = DAY0 + 30 * MIN, DAY0 + 3 * HOUR + 10 * MIN
    db = _DB(
        {"BTC": [(DAY0, BTC_PX), (entry, BTC_PX), (late, BTC_PX)]},
        {
            "BTC": [
                (DAY0, 0.008, 0.008),
                (DAY0 + HOUR + 30 * MIN, 0.016, 0.016),
                # Published after the 03:00 boundary: must never be used.
                (DAY0 + 3 * HOUR + 5 * MIN, 0.5, 0.5),
            ]
        },
    )
    # The hole in the candles forces a gap flatten on the late bar.
    _, res = _run(db, _Scripted({("BTC", entry): "long"}))
    (trade,) = res["trades"]
    assert trade["exit_reason"] == "research_gap_flatten"
    assert trade["funding_paid"] == pytest.approx(-(1.0 + 2.0 + 2.0))
    _assert_invariant(res)


def test_funding_notional_uses_last_price_known_before_the_boundary() -> None:
    entry, exit_ = DAY0 + 30 * MIN, DAY0 + HOUR + 10 * MIN
    db = _DB(
        {
            "BTC": _flat(DAY0, entry, BTC_PX)
            + _flat(entry + MIN, DAY0 + HOUR - MIN, 50_200.0)
            # The 01:00 bar's own close must not value the 01:00 settlement.
            + _flat(DAY0 + HOUR, exit_, 50_300.0)
        },
        {"BTC": [(DAY0, 0.008, 0.008)]},
    )
    _, res = _run(db, _Scripted({("BTC", entry): "long"}, [("BTC", exit_)]))
    (trade,) = res["trades"]
    assert trade["funding_paid"] == pytest.approx(-50_200.0 * trade["size"] * 0.001, abs=1e-4)
    _assert_invariant(res)


def test_funding_at_midnight_counts_towards_the_new_day() -> None:
    midnight = DAY0 + 86_400_000
    entry = midnight - 30 * MIN
    db = _DB(
        {"BTC": _flat(entry - MIN, midnight + 5 * MIN, BTC_PX)},
        {"BTC": [(entry - MIN, 0.008, 0.008)]},
    )
    engine, res = _run(
        db, _Scripted({("BTC", entry): "long"}, [("BTC", midnight + 5 * MIN)]),
    )
    # Funding (-1.0) and the close (-0.9) both belong to the second day.
    assert engine._daily_pnl == pytest.approx(-1.9)
    _assert_invariant(res)


def _two_symbol_run(
    symbols: Sequence[str],
) -> Tuple[BacktestEngine, Dict[str, Any]]:
    end = DAY0 + 3 * HOUR
    # Prices step at 01:00, so a stale mark would show in the curve.
    btc = _flat(DAY0, DAY0 + HOUR - MIN, BTC_PX) + _flat(DAY0 + HOUR, end, 50_200.0)
    eth = _flat(DAY0, DAY0 + HOUR - MIN, ETH_PX) + _flat(DAY0 + HOUR, end, 2_010.0)
    db = _DB(
        {"BTC": btc, "ETH": eth},
        {"BTC": [(DAY0, 0.008, 0.008)], "ETH": [(DAY0, -0.016, -0.016)]},
    )
    strategy = _Scripted(
        {("BTC", DAY0 + 10 * MIN): "long", ("ETH", DAY0 + 20 * MIN): "short"},
    )
    return _run(db, strategy, symbols=symbols)


def test_processing_order_at_equal_timestamps_does_not_matter() -> None:
    _, a = _two_symbol_run(("BTC", "ETH"))
    _, b = _two_symbol_run(("ETH", "BTC"))
    assert a["capital"] == pytest.approx(b["capital"])
    assert [t for t, _ in a["equity_curve"]] == [t for t, _ in b["equity_curve"]]
    assert [v for _, v in a["equity_curve"]] == pytest.approx(
        [v for _, v in b["equity_curve"]]
    )
    key = lambda t: t["symbol"]  # noqa: E731
    for ta, tb in zip(sorted(a["trades"], key=key), sorted(b["trades"], key=key)):
        assert ta["pnl_usd"] == pytest.approx(tb["pnl_usd"])
        assert ta["funding_paid"] == pytest.approx(tb["funding_paid"])


def test_equity_curve_marks_every_open_position() -> None:
    engine, res = _two_symbol_run(("BTC", "ETH"))
    trades = {t["symbol"]: t for t in res["trades"]}
    btc, eth = trades["BTC"], trades["ETH"]
    curve = dict(res["equity_curve"])

    entry_fees = (btc["entry_price"] * btc["size"] + eth["entry_price"] * eth["size"]) * FEE
    mtm = (50_200.0 - btc["entry_price"]) * btc["size"]
    mtm += (eth["entry_price"] - 2_010.0) * eth["size"]
    # One settlement each (01:00): BTC long pays, ETH short pays (rate < 0).
    funding = -btc["entry_price"] * btc["size"] * 0.001
    funding += -eth["entry_price"] * eth["size"] * 0.002
    assert curve[DAY0 + HOUR] == pytest.approx(
        CAPITAL - entry_fees + funding + mtm, abs=1e-3,
    )

    last_ts, last_value = res["equity_curve"][-1]
    assert last_ts == DAY0 + 3 * HOUR
    assert last_value == pytest.approx(res["capital"])
    assert len({t for t, _ in res["equity_curve"]}) == len(res["equity_curve"])
    _assert_invariant(res)

    peak, worst = CAPITAL, 0.0
    for _, value in res["equity_curve"]:
        peak = max(peak, value)
        worst = max(worst, (peak - value) / peak)
    assert engine._peak_capital == pytest.approx(peak)
    assert engine._max_drawdown_pct == pytest.approx(worst)


def test_equity_curve_is_sampled_on_bars_without_a_signal() -> None:
    end = DAY0 + 2 * HOUR
    db = _DB({"BTC": _flat(DAY0, end, BTC_PX)})
    strategy = _Scripted(
        {("BTC", DAY0 + 5 * MIN): "long"}, [("BTC", DAY0 + 10 * MIN)],
    )
    _, res = _run(db, strategy)
    assert [t for t, _ in res["equity_curve"]] == [DAY0, DAY0 + HOUR, end]
    assert res["equity_curve"][-1][1] == pytest.approx(9999.10)


def test_invariant_over_several_trades() -> None:
    end = DAY0 + 6 * HOUR
    db = _DB(
        {"BTC": _flat(DAY0, end, BTC_PX), "ETH": _flat(DAY0, end, ETH_PX)},
        {"BTC": [(DAY0, 0.0001, 0.0008)], "ETH": [(DAY0, -0.0003, -0.0024)]},
    )
    strategy = _Scripted(
        {
            ("BTC", DAY0 + 30 * MIN): "long",
            ("ETH", DAY0 + 45 * MIN): "long",
            ("BTC", DAY0 + 3 * HOUR): "short",
        },
        [("BTC", DAY0 + 2 * HOUR), ("ETH", DAY0 + 4 * HOUR)],
    )
    engine, res = _run(db, strategy, symbols=("BTC", "ETH"))
    assert len(res["trades"]) == 3
    _assert_invariant(res)
    assert engine._daily_pnl == pytest.approx(res["capital"] - CAPITAL, abs=1e-9)
