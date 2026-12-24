"""Liquidate.Fun paper experiment — EXPERIMENT class, zero evidence claimed.

Phase 1 delivers only the API clients (Liquidate.Fun data API + Marin LLM)
and a one-shot probe. Paper-only forever: this package must never import an
exchange order client nor read Hyperliquid keys (frozen prereg §0,
notes/liquidatefun-experiment-prereg-2026-11-27.md).
"""
from __future__ import annotations

__all__ = ["client", "marin_client", "keyload"]
