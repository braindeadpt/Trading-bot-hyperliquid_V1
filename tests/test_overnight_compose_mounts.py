"""Regression test: the overnight compose service must mount the data it reads.

bots-01 finding 2026-12-19: a child service's ``volumes:`` key REPLACES the
base list under YAML merge keys (no concatenation). The overnight service
ran since host provision (2026-10-23) without /data — the runner opened an
empty container-layer research DB and every nightly session died on
"dvol_daily has no closes". Equally, ``database.path: data/live/bot.db``
resolves repo-relative against CWD (/opt/hyperliquid), so the live candle
source needs its own mount at that path — /data alone is not sufficient.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy" / "linux" / "compose.yaml"


def _overnight_volumes() -> list:
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    return list(doc["services"]["overnight"]["volumes"])


def test_overnight_mounts_data_root() -> None:
    """research.database.path = /data/research/hyperliquid.db (bot.env)
    requires the host data root at /data."""
    assert "/srv/hl/data:/data" in _overnight_volumes()


def test_overnight_mounts_live_db_repo_relative() -> None:
    """database.path = data/live/bot.db resolves against the container CWD
    (/opt/hyperliquid), not /data — the candle source for any backtest
    window past the research-DB freeze lives here."""
    assert "/srv/hl/data/live:/opt/hyperliquid/data/live" in _overnight_volumes()


def test_overnight_keeps_research_dir_and_queue_binds() -> None:
    """The service's own volumes (status/lock writability, ro queue) must
    survive any future edit — they are the point of the override."""
    vols = _overnight_volumes()
    assert "/srv/hl/data/research:/opt/hyperliquid/data/research" in vols
    assert any(v.endswith(":ro") and "QUEUE.md" in v for v in vols)


def test_overnight_mounts_host_logs() -> None:
    """LOG_DIR = ROOT/logs in overnight_nightly.py — without this mount the
    session logs die with the container layer on every recreate and there
    is no post-mortem for a failed night (owner 2026-12-19)."""
    assert "/srv/hl/logs:/opt/hyperliquid/logs" in _overnight_volumes()
