"""GET /api/overview — polling consolidation bundle contract.

The bundle must mirror the standalone endpoints exactly: same section keys,
same payload shapes, shared TTL cache keys. These tests pin the contract
the frontend's consolidated polling depends on, without a browser.
"""
from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.unit

from src.dashboard.web import create_app  # noqa: E402


@pytest.fixture()
def client():
    app, socketio, _emit = create_app({"cors_allowed_origins": ["*"]})
    app.config["TESTING"] = True
    return app.test_client()


def test_overview_principal_sections_present(client):
    resp = client.get("/api/overview")
    assert resp.status_code == 200
    data = json.loads(resp.get_data(as_text=True))
    for key in ("status", "portfolio", "topbar", "feed"):
        assert key in data, f"section {key} missing from principal bundle"
    assert isinstance(data["feed"], dict) and "rows" in data["feed"]
    assert isinstance(data["topbar"], dict)
    # research sections are opt-in, not bundled by default
    assert "paper_strategies" not in data
    assert "gate" not in data


def test_overview_research_sections_with_include(client):
    resp = client.get("/api/overview?include=research")
    assert resp.status_code == 200
    data = json.loads(resp.get_data(as_text=True))
    for key in ("paper_strategies", "hypotheses", "paper_ledger",
                "execution_pnl", "execution_divergence", "shadow_panel",
                "research_watchdogs", "liquidatefun_status",
                "liquidatefun_models", "liquidatefun_nav", "dvol", "gate"):
        assert key in data, f"research section {key} missing"


def test_overview_matches_standalone_endpoints(client):
    """Same shapes as the standalone routes — the consolidation must not
    transform anything."""
    bundle = json.loads(client.get("/api/overview").get_data(as_text=True))
    topbar = json.loads(client.get("/api/topbar").get_data(as_text=True))
    assert sorted(bundle["topbar"].keys()) == sorted(topbar.keys())
    feed = json.loads(client.get("/api/paper_trades_feed").get_data(as_text=True))
    assert sorted(bundle["feed"].keys()) == sorted(feed.keys())
    status = json.loads(client.get("/api/status").get_data(as_text=True))
    assert sorted(bundle["status"].keys()) == sorted(status.keys())


def test_static_versioned_asset_is_immutable(client):
    """Fingerprinted assets (?v=N) cache for a year; everything else no-store."""
    css = client.get("/static/dashboard.css?v=22")
    if css.status_code == 200:
        assert "immutable" in css.headers.get("Cache-Control", "")
    shell = client.get("/")
    assert "no-store" in shell.headers.get("Cache-Control", "")
    assert "immutable" not in shell.headers.get("Cache-Control", "")
