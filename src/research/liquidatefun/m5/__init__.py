"""M5 — the autonomous learning agent of the Liquidate.Fun experiment.

Two loops, strictly separated (owner directive 2026-12-19, plan §FASE 6):
- ``engine`` — the deterministic trading loop: applies the active spec to
  recorded data, decides through paper.py exactly like M1–M4;
- ``research`` — the Marin tool-calling research loop: studies, backtests,
  stages candidate specs; never touches the ledger or any execution path.

The spec pipeline is data-only: no eval/exec/compile/dynamic import exists
anywhere in this package.
"""
