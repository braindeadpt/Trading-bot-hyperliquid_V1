"""The shadow outcome evaluator must use each strategy's own max-hold horizon."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from src.research.shadow_outcome_evaluator import (
    SKIP_UNKNOWN_HORIZON,
    evaluate_shadow_decisions,
    resolve_max_hold_ms,
    scoreboard_key,
)
from src.research.shadow_recorder import ShadowDecision, build_enriched_market_snapshot
from src.strategies.factory import _REGISTRY_BY_NAME, _instantiate_from_registry
from src.utils.config import Config, load_config

pytestmark = [pytest.mark.unit]

_SETTINGS = Path(__file__).resolve().parent.parent / "config" / "settings.yaml"


def _own_hold_ms(strategy: Any) -> int:
    if hasattr(strategy, "MAX_HOLD_MS"):
        return int(strategy.MAX_HOLD_MS)
    if hasattr(strategy, "MAX_HOLD_MINUTES"):
        return int(float(strategy.MAX_HOLD_MINUTES) * 60_000)
    return int(float(strategy.MAX_HOLD_HOURS) * 3_600_000)


@pytest.mark.parametrize("name", sorted(_REGISTRY_BY_NAME))
def test_horizon_matches_strategy_with_real_config(name: str) -> None:
    cfg = load_config(_SETTINGS)
    path, cls = _REGISTRY_BY_NAME[name]
    strategy = _instantiate_from_registry(cfg, path, cls, force=True)
    assert strategy is not None
    assert resolve_max_hold_ms(name, cfg) == _own_hold_ms(strategy)


@pytest.mark.parametrize("name", sorted(_REGISTRY_BY_NAME))
def test_horizon_matches_strategy_defaults(name: str) -> None:
    _, cls = _REGISTRY_BY_NAME[name]
    assert resolve_max_hold_ms(name, Config({})) == _own_hold_ms(cls({}))


def test_unknown_strategy_has_no_horizon() -> None:
    assert resolve_max_hold_ms("NoSuchStrategy", Config({})) is None


def test_unknown_strategy_is_skipped_without_breaking_the_run(tmp_path: Path) -> None:
    def _decision(strategy: str, row_id: int) -> ShadowDecision:
        return ShadowDecision(
            symbol="BTC",
            strategy=strategy,
            variant="phase08_shadow",
            side="long",
            would_enter=True,
            reason="entry_signal",
            timestamp_ms=1_000_000 + row_id,
            market_snapshot=build_enriched_market_snapshot(
                price=100.0,
                confidence=0.7,
                stop_loss_pct=0.01,
                take_profit_pct=0.02,
                size_pct=0.01,
            ),
            row_id=row_id,
        )

    loaded: list = []

    def _loader(symbol: str, ts: int, max_hold: int):
        loaded.append(max_hold)
        return [], "test"

    boards = evaluate_shadow_decisions(
        [_decision("RetiredThing", 1), _decision("LeadLag", 2)],
        config=Config({}),
        research_db_path=tmp_path / "r.db",
        live_db_path=None,
        candle_loader=_loader,
    )
    retired = boards[scoreboard_key("RetiredThing", "phase08_shadow")]
    assert retired.n_evaluated == 0
    assert retired.skip_reasons == {SKIP_UNKNOWN_HORIZON: 1}
    assert loaded == [90_000]
