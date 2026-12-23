"""Browser tests for the Principal-view reorganization — items 5, 9 and 10
of the owner spec, against the real Flask app booted with synthetic fixture
data (no network, no keys, no paid data):

- item 5: the trades feed renders 15 rows, «ver mais» reveals 15 more and
  the strategy filter narrows the rows honestly;
- item 9: recolha problems (stopped collector, stale endpoint data, key
  expiring in < 7 days) surface in the top alert banner even with the
  recolha section collapsed — and disappear when collection is healthy;
- item 10: sections opened by the user survive poll re-renders and full
  page reloads (localStorage-persisted).

Skipped when playwright or its chromium build is unavailable (CI runners
without browsers) — never a false failure. One chromium instance and one
server boot are shared across the module where possible — the pre-push
gate has a hard time budget and per-test launches dominated the cost.
"""
from __future__ import annotations

import socket
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration_offline

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "manual"))

try:
    from playwright.sync_api import sync_playwright
    _HAS_PW = True
except Exception:  # noqa: BLE001
    _HAS_PW = False


def _chromium_available() -> bool:
    if not _HAS_PW:
        return False
    try:
        from playwright.sync_api import sync_playwright as sp
        with sp() as p:
            b = p.chromium.launch()
            b.close()
        return True
    except Exception:  # noqa: BLE001
        return False


# computed once at import — a per-decorator call would launch chromium once
# per test at collection time just to answer the same question
_CHROMIUM_OK = _chromium_available()

requires_chromium = pytest.mark.skipif(
    not _CHROMIUM_OK,
    reason="playwright chromium not installed in this environment")

MINUTE_MS = 60_000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _five_days_out() -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")


def seed_recorder_cycles(lf_dir: Path, *, access_until: str = "2027-06-01",
                         stale_hl_orders: bool = False) -> None:
    """Healthy recorder cycles — fresh rows in every endpoint table so the
    payload state is «running». ``stale_hl_orders`` ages only the hl_orders
    rows past the 3× cadence threshold (45 min) — snapshot stays fresh, so
    collection keeps the «running» state while one endpoint is stale."""
    now = _now_ms()
    rec = sqlite3.connect(str(lf_dir / "recorder.db"))
    cols = ("ts_fetch_ms INTEGER, coin TEXT, as_of TEXT, age_s REAL,"
            " alerts_json TEXT, ok INTEGER, cause TEXT")
    for table, age in (("snapshot_cycles", 120.0), ("hl_orders_cycles", 300.0),
                       ("carry_cycles", 600.0), ("health_cycles", 600.0)):
        rec.execute(
            f"CREATE TABLE IF NOT EXISTS {table} (id INTEGER PRIMARY KEY, {cols})")
        fetch = now - 2 * MINUTE_MS
        if stale_hl_orders and table == "hl_orders_cycles":
            fetch = now - 50 * MINUTE_MS
            age = 3000.0
        rec.execute(
            f"INSERT INTO {table} (ts_fetch_ms,coin,as_of,age_s,alerts_json,ok,cause)"
            " VALUES (?,?,?,?,NULL,1,NULL)",
            (fetch, "BTC", "2026-12-23T13:00:00Z", age))
    try:
        rec.execute("ALTER TABLE health_cycles ADD COLUMN access_until TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    rec.execute("UPDATE health_cycles SET access_until=?", (access_until,))
    rec.commit()
    rec.close()


def boot_server(lf_dir: Path, *, clear_cache: bool = False):
    """Boot the real Flask app against the fixture LF dir."""
    import src.research.paper_trades as pt
    pt._LF_DIR = lf_dir
    from werkzeug.serving import make_server
    import src.dashboard.web as webmod
    from src.dashboard.web import create_app
    # the TTL cache is module-global — variant tests clear it explicitly so
    # a second boot never serves the previous variant's cached payloads
    if clear_cache:
        with webmod._ttl_lock:
            webmod._ttl_store.clear()
    app, _socketio, _emit = create_app({"cors_allowed_origins": ["*"]})
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = make_server("127.0.0.1", port, app, threaded=True)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/health", timeout=2) as r:
                if r.status == 200:
                    break
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    return base, server


def _open_page(browser, base, width=1440):
    page = browser.new_page(viewport={"width": width, "height": 1600})
    page.goto(base + "/", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_selector(".lfm-card", timeout=60000)
    page.wait_for_timeout(1200)
    return page


@pytest.fixture(scope="module", autouse=True)
def _restore_lf_dir():
    """boot_server assigns ``pt._LF_DIR`` directly — the Flask app reads it
    per request, so it cannot be monkeypatched around a single boot. That
    direct assignment must not leak past this module: the fixture LF data
    (LF-M4 ETH trades) otherwise pollutes later battery tests that read the
    real path, e.g. ``test_feed_labels_each_arm``."""
    import src.research.paper_trades as pt
    prev = pt._LF_DIR
    yield
    pt._LF_DIR = prev


@pytest.fixture(scope="module")
def lf_fixture():
    from dash_screenshot_harness import build_fixture_lf_dir
    tmp = Path(tempfile.mkdtemp(prefix="lftest-"))
    return build_fixture_lf_dir(tmp)


@pytest.fixture(scope="module")
def pw_browser():
    """One chromium for the whole module — per-test launches dominated the
    cost of this suite and the gate has a hard time budget."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture(scope="module")
def shared_server(lf_fixture):
    """One server for the tests that only read the default fixture — the
    fixture data never changes underneath them."""
    base, srv = boot_server(lf_fixture, clear_cache=True)
    yield base
    srv.shutdown()
    srv.server_close()


@requires_chromium
def test_item5_feed_pagination_and_filter(pw_browser, shared_server):
    """15 rows by default; «ver mais» adds 15; the strategy filter narrows
    rows to the chosen strategy only."""
    page = _open_page(pw_browser, shared_server)
    try:
        page.wait_for_selector("#feed-tbody tr", timeout=30000)
        n = page.evaluate("document.querySelectorAll('#feed-tbody tr').length")
        assert n == 15, f"expected 15 rows by default, got {n}"
        btn = page.locator("#feed-more")
        assert btn.is_visible(), "ver mais button missing"
        assert "restantes" in btn.inner_text()
        btn.click()
        page.wait_for_timeout(300)
        n2 = page.evaluate("document.querySelectorAll('#feed-tbody tr').length")
        assert n2 == 30, f"expected 30 rows after ver mais, got {n2}"
        page.select_option("#feed-filter", "LF-M1")
        page.wait_for_timeout(300)
        strats = page.evaluate(
            "[...document.querySelectorAll('#feed-tbody tr td.fd-strat')]"
            ".map(td => td.textContent)")
        assert strats, "filter produced zero rows"
        assert set(strats) == {"LF-M1"}, f"filter leaked rows: {set(strats)}"
        shown = page.evaluate("document.querySelectorAll('#feed-tbody tr').length")
        assert shown <= 15, "filter must reset pagination to the first page"
    finally:
        page.close()


@requires_chromium
def test_item9_recolha_problem_in_top_banner(pw_browser, shared_server):
    """The default fixture has no recorder cycles — collection stopped.
    The warning must be visible in the top banner even with the recolha
    fold collapsed (it is closed by default)."""
    page = _open_page(pw_browser, shared_server)
    try:
        assert not page.locator("#lf-fold").evaluate("d => d.open")
        banner = page.locator("#alert-banner")
        assert banner.is_visible(), "alert banner hidden despite stopped recolha"
        txt = page.locator("#alert-items").inner_text()
        assert "Recolha" in txt, f"recolha warning missing from banner: {txt!r}"
    finally:
        page.close()


@requires_chromium
def test_item9_no_banner_when_recolha_healthy(pw_browser):
    """Healthy cycles + key valid for months → no recolha items in the
    banner. Then a key expiring in 5 days → the key warning appears."""
    # own fixture dir — mutating the shared one would couple this test to
    # the execution order of the stopped-collection test above
    from dash_screenshot_harness import build_fixture_lf_dir
    lf_fixture = build_fixture_lf_dir(Path(tempfile.mkdtemp(prefix="lftest9-")))
    seed_recorder_cycles(lf_fixture, access_until="2027-06-01")
    base, srv = boot_server(lf_fixture, clear_cache=True)
    try:
        page = _open_page(pw_browser, base)
        try:
            page.wait_for_timeout(2000)
            banner_txt = ""
            if page.locator("#alert-banner").is_visible():
                banner_txt = page.locator("#alert-items").inner_text()
            assert "Recolha" not in banner_txt, (
                f"healthy recolha must not warn: {banner_txt!r}")
        finally:
            page.close()
    finally:
        srv.shutdown()
        srv.server_close()
    # key expiring in 5 days → key warning in the banner
    seed_recorder_cycles(lf_fixture, access_until=_five_days_out())
    base, srv = boot_server(lf_fixture, clear_cache=True)
    try:
        page = _open_page(pw_browser, base)
        try:
            page.wait_for_timeout(2000)
            assert page.locator("#alert-banner").is_visible()
            txt = page.locator("#alert-items").inner_text()
            assert "chave" in txt.lower(), f"key-expiry warning missing: {txt!r}"
        finally:
            page.close()
    finally:
        srv.shutdown()
        srv.server_close()
    # one stale endpoint (hl_orders aged past 3× its 15-min cadence) while
    # collection itself keeps running → the dados-velhos warning fires
    lf2 = build_fixture_lf_dir(Path(tempfile.mkdtemp(prefix="lftest9s-")))
    seed_recorder_cycles(lf2, stale_hl_orders=True)
    base, srv = boot_server(lf2, clear_cache=True)
    try:
        page = _open_page(pw_browser, base)
        try:
            page.wait_for_timeout(2000)
            assert page.locator("#alert-banner").is_visible()
            txt = page.locator("#alert-items").inner_text()
            assert "dados velhos" in txt, f"stale-data warning missing: {txt!r}"
            assert "hl_orders" in txt, f"stale endpoint not named: {txt!r}"
        finally:
            page.close()
    finally:
        srv.shutdown()
        srv.server_close()


@requires_chromium
def test_item10_open_sections_survive_poll_and_reload(pw_browser, lf_fixture):
    """A fold opened by the user stays open across poll re-renders and a
    full page reload (localStorage persistence)."""
    base, srv = boot_server(lf_fixture, clear_cache=True)
    try:
        page = _open_page(pw_browser, base)
        try:
            page.locator("#fold-arquivo > summary").click()
            assert page.locator("#fold-arquivo").evaluate("d => d.open")
            # force a research re-render cycle — the fold is static HTML but
            # its state must also survive the models innerHTML swap
            page.evaluate("typeof pollResearch === 'function' && pollResearch()")
            page.wait_for_timeout(1500)
            assert page.locator("#fold-arquivo").evaluate("d => d.open"), (
                "fold closed after poll re-render")
            # card details — the models poll replaces innerHTML entirely
            first = page.locator(".lfm-card details.lfm-details").first
            first.locator("summary").click()
            assert first.evaluate("d => d.open")
            page.evaluate("typeof pollResearch === 'function' && pollResearch()")
            page.wait_for_timeout(1500)
            assert page.locator(
                ".lfm-card details.lfm-details").first.evaluate("d => d.open"), (
                "card details closed after models re-render")
            # full reload — localStorage restores both
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector(".lfm-card", timeout=60000)
            page.wait_for_timeout(1000)
            assert page.locator("#fold-arquivo").evaluate("d => d.open"), (
                "fold closed after reload")
            assert page.locator(
                ".lfm-card details.lfm-details").first.evaluate("d => d.open"), (
                "card details closed after reload")
        finally:
            page.close()
    finally:
        srv.shutdown()
        srv.server_close()
