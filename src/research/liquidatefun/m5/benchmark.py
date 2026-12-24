"""Compatibility wrapper for the model-generic Liquidate.Fun benchmark.

The implementation now lives in ``src.research.liquidatefun.benchmark``
because the owner directive of 2026-12-19 makes the same B1/B2 controls
apply to M1–M5. This module keeps the original M5 import path stable for
existing daemons, scripts and tests.
"""
from __future__ import annotations

from ..benchmark import (  # noqa: F401 — intentional re-export
    MIN_N_INDEP,
    N_REPLICAS,
    PRICE_LOOKBACK_MIN,
    RandomBenchmark,
    candidato_passes,
    valid_entry_slots,
    _nearest_rank_pct,
    _pf,
)

# Original constant name used by the first M5 benchmark implementation.
EXIT_CANDLE_LOOKBACK_MIN = PRICE_LOOKBACK_MIN

__all__ = [
    "EXIT_CANDLE_LOOKBACK_MIN",
    "MIN_N_INDEP",
    "N_REPLICAS",
    "RandomBenchmark",
    "candidato_passes",
    "valid_entry_slots",
    "_nearest_rank_pct",
    "_pf",
]
