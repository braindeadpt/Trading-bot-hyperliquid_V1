"""Behavioural test for the feed_cadence watchdog row text in the dashboard
template — extracts the pure ``_cadenceStatusText`` function from
index.html and evaluates it in node against the state matrix.

Owner contract (2026-12-23):
  * available=false renders "sem dados" + the backend reason — never
    "cadência ok" and never the string "null";
  * with data the report age is shown;
  * a report older than 12h is marked as stale.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "src" / "dashboard" / "templates" / "index.html"


def _extract_fn() -> str:
    src = TEMPLATE.read_text(encoding="utf-8")
    m = re.search(
        r"(function _cadenceStatusText\(w\) \{.*?\n\})\n",
        src,
        flags=re.DOTALL,
    )
    assert m, "_cadenceStatusText not found in index.html"
    return m.group(1)


def _eval_status(w: dict) -> str:
    harness = (
        _extract_fn()
        + "\nconsole.log(_cadenceStatusText("
        + json.dumps(w)
        + "));"
    )
    out = subprocess.run(
        ["node", "-e", harness],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert out.returncode == 0, f"node failed: {out.stderr[:300]}"
    return out.stdout.strip()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_available_false_shows_sem_dados_and_reason():
    txt = _eval_status({
        "available": False,
        "reason": "supervisor ainda não persistiu o relatório de cadência",
        "feeds": [],
        "triggered": False,
        "current": None,
    })
    assert txt.startswith("sem dados")
    assert "supervisor" in txt
    assert "cadência ok" not in txt
    assert "null" not in txt.lower()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_available_false_without_reason_never_null():
    txt = _eval_status({"available": False, "feeds": [], "triggered": True})
    assert txt == "sem dados"
    assert "null" not in txt.lower()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_fresh_report_shows_age_not_stale():
    txt = _eval_status({
        "available": True, "feeds": [], "triggered": False,
        "artifact_age_s": 1800.0,
    })
    assert "cadência ok" in txt
    assert "relatório há 30min" in txt
    assert "antigo" not in txt


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_report_older_than_12h_marked_stale():
    txt = _eval_status({
        "available": True, "feeds": [], "triggered": False,
        "artifact_age_s": 13 * 3600.0,
    })
    assert "antigo" in txt
    assert "relatório há 13h" in txt
    fresh = _eval_status({
        "available": True, "feeds": [], "triggered": False,
        "artifact_age_s": 11.9 * 3600.0,
    })
    assert "antigo" not in fresh


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_degrading_still_wins_with_age_shown():
    txt = _eval_status({
        "available": True,
        "feeds": [{"feed": "liquidation_okx"}],
        "triggered": True,
        "artifact_age_s": 600.0,
    })
    assert "DEGRADING (1 feed(s))" in txt
    assert "antigo" not in txt
