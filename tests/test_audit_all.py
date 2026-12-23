"""Tests for audit_all.py component health-check exit semantics."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AUDIT_ALL = ROOT / "audit_all.py"

pytestmark = pytest.mark.unit


def test_audit_all_accumulates_failures_shows_all_and_exits_one() -> None:
    """A failing strategy must not stop later checks nor exit zero."""
    child_code = r'''
import runpy
import sys
import types

broken_module = types.ModuleType("src.strategies.vwap_deviation")

class BrokenVWAPDeviation:
    def __init__(self, *_args):
        raise RuntimeError("boom for audit_all regression")

broken_module.VWAPDeviation = BrokenVWAPDeviation
sys.modules["src.strategies.vwap_deviation"] = broken_module
runpy.run_path(sys.argv[1], run_name="__main__")
'''

    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", child_code, str(AUDIT_ALL)],
        cwd=str(ROOT), capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 1
    out = result.stdout
    assert out.count("[FAIL] VWAPDeviation") == 2
    assert "10. Strategy signal generation" in out
    assert "[OK] VolatilityBreakout" in out
    assert "2 component check(s) failed" in out
def test_audit_all_healthy_repo_exits_zero_without_failures() -> None:
    """The healthy checkout must exit 0 with no [FAIL] lines — the living
    proof that the fail-closed exit code does not break CI on pre-existing
    debt (and the tripwire if such debt ever appears)."""
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(AUDIT_ALL)],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60,
    )
    assert "HEALTH CHECK COMPLETE" in result.stdout
    assert "[FAIL]" not in result.stdout, (
        f"pre-existing component failures must be reported before fixing: "
        f"{result.stdout[-2000:]}"
    )
    assert result.returncode == 0, result.stdout[-1500:] + result.stderr[-800:]
