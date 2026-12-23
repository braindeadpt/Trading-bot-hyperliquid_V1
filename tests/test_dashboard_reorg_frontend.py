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


def boot_server(lf_dir: Path, *, clear_cache: bool = False,
                with_research: bool = True, with_engine: bool = True):
    """Boot the real Flask app against the fixture LF dir. By default the
    full fixture world is wired — shadow ledgers (Carry/Unlock/Boros/ResMom)
    and the stub engine — so the positions table and the motor block render
    honest fixture data."""
    import src.research.paper_trades as pt
    pt._LF_DIR = lf_dir
    from werkzeug.serving import make_server
    import src.dashboard.web as webmod
    from src.dashboard.web import create_app
    if with_research:
        from dash_screenshot_harness import (
            build_fixture_research_dir, build_fixture_live_dir)
        res_base = Path(tempfile.mkdtemp(prefix="lfres-"))
        pt._RESEARCH = build_fixture_research_dir(res_base)
        pt._LIVE = build_fixture_live_dir(res_base)
    if with_engine:
        from dash_screenshot_harness import make_fake_engine
        webmod._engine = make_fake_engine(_now_ms())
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
    """boot_server assigns ``pt._LF_DIR``/``pt._RESEARCH``/``web._engine``
    directly — the Flask app reads them per request, so they cannot be
    monkeypatched around a single boot. Those direct assignments must not
    leak past this module: fixture data (LF-M4 ETH trades, shadow-ledger
    positions) otherwise pollutes later battery tests that read the real
    paths, e.g. ``test_feed_labels_each_arm``."""
    import src.research.paper_trades as pt
    import src.dashboard.web as webmod
    prev_lf, prev_res, prev_live = pt._LF_DIR, pt._RESEARCH, pt._LIVE
    prev_engine = webmod._engine
    yield
    pt._LF_DIR = prev_lf
    pt._RESEARCH = prev_res
    pt._LIVE = prev_live
    webmod._engine = prev_engine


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
def test_item1_positions_all_strategies_and_resmom_expand(pw_browser, shared_server):
    """The unified positions table carries one row per source — LF models,
    motor, CarryA1, UnlockShort, Boros and the aggregated ResMom arm-A
    basket — and the ResMom row expands into per-leg detail on click."""
    page = _open_page(pw_browser, shared_server)
    try:
        page.wait_for_selector("#openpos-tbody tr", timeout=30000)
        page.wait_for_function(
            "document.querySelector('#openpos-tbody') && "
            "!document.querySelector('#openpos-tbody').textContent.includes('Waiting')",
            timeout=30000)
        srcs = page.evaluate(
            "[...document.querySelectorAll('#openpos-tbody tr td.fd-strat')]"
            ".map(td => td.textContent.trim())")
        for expected in ("LF-M2", "LF-M4", "CarryA1", "UnlockShort", "Boros", "ResMom"):
            assert any(expected in s for s in srcs), (
                f"positions table missing {expected}: {sorted(set(srcs))}")
        # the motor row — the fixture engine holds ETH long for JevJudge
        assert any("jevjudge" in s.lower() for s in srcs), (
            f"motor row missing: {sorted(set(srcs))}")
        # ResMom aggregates the 10-leg basket into a single row
        agg = page.locator("tr.openpos-agg").first
        assert "10" in agg.inner_text(), f"ResMom aggregate row: {agg.inner_text()!r}"
        legs_before = page.evaluate(
            "document.querySelectorAll('tr.openpos-leg').length")
        assert legs_before > 0, "no resmom detail legs rendered"
        hidden = page.evaluate(
            "[...document.querySelectorAll('tr.openpos-leg')]"
            ".filter(tr => tr.style.display === 'none').length")
        assert hidden == legs_before, "detail legs must start collapsed"
        agg.click()
        page.wait_for_timeout(200)
        visible = page.evaluate(
            "[...document.querySelectorAll('tr.openpos-leg')]"
            ".filter(tr => tr.style.display !== 'none').length")
        assert visible == legs_before, "click did not expand the resmom detail"
        leg_txt = page.evaluate(
            "[...document.querySelectorAll('tr.openpos-leg')]"
            ".map(tr => tr.textContent).join(' ')")
        assert "DOGE" in leg_txt, f"leg detail missing symbols: {leg_txt[:200]}"
    finally:
        page.close()


@requires_chromium
def test_item2_money_format(pw_browser, shared_server):
    """Capital renders unsigned ($18 864,03 — nbsp thousands, decimal
    comma); gains carry «+»; zero or rounds-to-zero renders $0,00 with
    no sign anywhere."""
    page = _open_page(pw_browser, shared_server)
    try:
        cap = page.locator("#kpi-capital").inner_text()
        assert not cap.startswith(("+", "−", "-")), f"capital signed: {cap!r}"
        assert cap == "$18\xa0864,03", f"capital format: {cap!r}"
        # a real gain in the fixture — motor daily pnl +41,20
        daily = page.locator("#kpi-daily-total").inner_text()
        assert daily.startswith("+$"), f"gain missing plus: {daily!r}"
        # format-function invariants — the audit examples verbatim
        checks = page.evaluate("""({
            zero: fmtUsd(0), tiny: fmtUsd(0.004), tinyNeg: fmtUsd(-0.004),
            gain: fmtUsd(4.86), loss: fmtUsd(-4.86),
            bigBare: fmtUsdBare(18864.03), negBare: fmtUsdBare(-100),
        })""")
        assert checks["zero"] == "$0,00", checks
        assert checks["tiny"] == "$0,00", checks
        assert checks["tinyNeg"] == "$0,00", checks
        assert checks["gain"] == "+$4,86", checks
        assert checks["loss"] == "−$4,86", checks
        assert checks["bigBare"] == "$18\xa0864,03", checks
        assert not checks["negBare"].startswith("+"), checks
    finally:
        page.close()


@requires_chromium
def test_item3_nav_full_width_real_fonts_distinct_colors(pw_browser, shared_server):
    """The NAV svg truly spans the panel content width at 1440px, its axis
    text is a real 12px on screen, and the six model colors are pairwise
    distinct."""
    page = _open_page(pw_browser, shared_server, width=1440)
    try:
        page.wait_for_selector("#lfm-nav svg", timeout=30000)
        geo = page.evaluate("""(() => {
            const panel = document.getElementById('lfm-nav');
            const svg = panel.querySelector('svg');
            const cs = getComputedStyle(panel);
            const inner = panel.clientWidth
                - parseFloat(cs.paddingLeft || 0) - parseFloat(cs.paddingRight || 0);
            return {svgW: svg.getBoundingClientRect().width, inner};
        })()""")
        assert geo["svgW"] >= geo["inner"] - 6, (
            f"nav svg {geo['svgW']:.0f}px does not fill panel inner {geo['inner']:.0f}px")
        # 1 user unit = 1 px — the svg is not scaled down, so font-size 12
        # in the markup is a real 12px on screen
        sizes = page.evaluate(
            "[...document.querySelectorAll('#lfm-nav svg text')]"
            ".map(t => parseFloat(getComputedStyle(t).fontSize))")
        assert sizes, "no svg axis text found"
        assert min(sizes) >= 12, f"svg text below 12px: {sizes}"
        # distinctness of what the user actually sees — the six series
        # strokes in the svg and the legend swatches must be pairwise
        # distinct (M1/M6 were identical before the audit fix)
        strokes = page.evaluate(
            "[...document.querySelectorAll('#lfm-nav svg path')]"
            ".map(p => p.getAttribute('stroke')).filter(Boolean)")
        assert len(strokes) == 6, f"expected 6 series paths, got {len(strokes)}"
        assert len(set(strokes)) == 6, f"series colors not distinct: {strokes}"
    finally:
        page.close()


@requires_chromium
def test_item4_card_statusline_and_details(pw_browser, shared_server):
    """Visible status is only «em posição» / «à espera de sinal» — or «em
    teste, não abre posições» for the dry M6. cluster and the
    a-avaliar/theta/no_signal line live inside Details, never at sight."""
    page = _open_page(pw_browser, shared_server)
    try:
        page.wait_for_selector(".lfm-card", timeout=30000)
        scan = page.evaluate("""[...document.querySelectorAll('.lfm-statusline')]
            .map(el => (el.querySelector('span') || el).textContent.trim())""")
        assert scan, "no scan lines rendered"
        allowed = ("em posição", "à espera de sinal", "em teste, não abre posições")
        for line in scan:
            assert any(a in line for a in allowed), f"unexpected visible status: {line!r}"
            assert "a avaliar" not in line, f"theta/no_signal leaked to sight: {line!r}"
            assert "cluster" not in line, f"cluster leaked to sight: {line!r}"
        # the fixture has no m6_start.json — M6 is dry and must say so
        m6 = page.evaluate("""(() => {
            const c = [...document.querySelectorAll('.lfm-card')]
                .find(el => el.textContent.includes('M6'));
            const s = c ? c.querySelector('.lfm-statusline span') : null;
            return s ? s.textContent : '';
        })()""")
        assert "em teste, não abre posições" in m6, f"M6 dry line: {m6!r}"
        # cluster/theta still exist — inside the collapsed details block
        det = page.evaluate("""[...document.querySelectorAll('.lfm-details')]
            .map(el => el.textContent).join(' ')""")
        assert "cluster" in det or "a avaliar" in det, (
            "details lost the cluster/theta info entirely")
    finally:
        page.close()


@requires_chromium
def test_item8_min_font_12px_main_view(pw_browser, shared_server):
    """Every visible text element in the Principal view computes at 12px
    or more — html and svg text included — at 1440px and at 375px."""
    probe = """(() => {
        const view = document.getElementById('view-main');
        const bad = [];
        const walk = view.querySelectorAll('*');
        for (const el of walk) {
            if (!el.getClientRects().length) continue;
            const fs = parseFloat(getComputedStyle(el).fontSize);
            if (fs < 12 && (el.textContent || '').trim()) {
                const own = [...el.childNodes].some(
                    n => n.nodeType === 3 && n.textContent.trim());
                if (own || el.tagName === 'text') {
                    const cls = el.className.baseVal !== undefined
                        ? el.className.baseVal : el.className;
                    bad.push(el.tagName + '.' + String(cls).split(' ')[0] + '=' + fs + 'px');
                }
            }
        }
        return [...new Set(bad)].slice(0, 12);
    })()"""
    for width in (1440, 375):
        page = _open_page(pw_browser, shared_server, width=width)
        try:
            page.wait_for_selector(".lfm-card", timeout=30000)
            bad = page.evaluate(probe)
            assert not bad, f"text below 12px at {width}px: {bad}"
        finally:
            page.close()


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


@requires_chromium
def test_fix_openpos_agg_toggles_open_and_closed(pw_browser, shared_server):
    """Owner audit round-3 fix 1: the ResMom aggregate disclosure must
    TOGGLE — open on the first tap, close on the second. The pre-fix logic
    treated ``style.display === ""`` as hidden, so once opened the second
    click computed «show» again and the detail never closed."""
    page = _open_page(pw_browser, shared_server)
    try:
        page.wait_for_selector("tr.openpos-agg", timeout=30000)

        def visible_legs():
            return page.evaluate(
                "[...document.querySelectorAll('tr.openpos-leg')]"
                ".filter(tr => tr.style.display !== 'none').length")

        n_legs = page.evaluate("document.querySelectorAll('tr.openpos-leg').length")
        assert n_legs > 0, "fixture must render resmom detail legs"
        assert visible_legs() == 0, "legs must start collapsed"
        page.locator("tr.openpos-agg").first.click()
        page.wait_for_timeout(150)
        assert visible_legs() == n_legs, "first click must open the detail"
        page.locator("tr.openpos-agg").first.click()
        page.wait_for_timeout(150)
        assert visible_legs() == 0, (
            "second click must close the detail again — pre-fix it re-opened")
    finally:
        page.close()


@requires_chromium
def test_fix_open_disclosure_survives_poll(pw_browser, shared_server):
    """Owner audit round-3 fix 2: disclosure state lives in stable keys,
    never in list position, and is restored when the poll rebuilds the
    innerHTML — the ResMom leg detail and the mobile ``m-open`` rows of
    both the trades feed and the positions table must stay open."""
    page = _open_page(pw_browser, shared_server)
    try:
        page.wait_for_selector("tr.openpos-agg", timeout=30000)
        # ── ResMom aggregate detail survives the poll ──
        page.locator("tr.openpos-agg").first.click()
        page.wait_for_timeout(150)
        assert page.evaluate(
            "[...document.querySelectorAll('tr.openpos-leg')]"
            ".some(tr => tr.style.display !== 'none')"), "detail must open"
        page.evaluate("typeof pollAll === 'function' && pollAll()")
        page.wait_for_timeout(1500)
        assert page.evaluate(
            "[...document.querySelectorAll('tr.openpos-leg')]"
            ".some(tr => tr.style.display !== 'none')"), (
            "resmom detail closed by poll re-render — state must be keyed")
    finally:
        page.close()

    # ── mobile m-open rows survive the poll — real 375px viewport ──
    page = pw_browser.new_page(viewport={"width": 375, "height": 800})
    page.goto(shared_server + "/", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_selector("#feed-tbody tr", timeout=60000)
    page.wait_for_timeout(1200)
    try:
        feed_row = page.locator("#feed-tbody tr:not(.feed-batch):not(.feed-leg)").first
        feed_row.click()
        page.wait_for_timeout(150)
        assert feed_row.evaluate("tr => tr.classList.contains('m-open')"), (
            "tap must expand the mobile trade row")
        pos_row = page.locator(
            "#openpos-tbody tr:not(.openpos-agg):not(.openpos-leg)").first
        pos_row.click()
        page.wait_for_timeout(150)
        assert pos_row.evaluate("tr => tr.classList.contains('m-open')"), (
            "tap must expand the mobile position row")
        page.evaluate("typeof pollAll === 'function' && pollAll()")
        page.wait_for_timeout(1500)
        feed_open = page.evaluate(
            "[...document.querySelectorAll('#feed-tbody tr')]"
            ".filter(tr => tr.classList.contains('m-open')).length")
        assert feed_open >= 1, (
            "mobile trade expansion lost on poll re-render")
        pos_open = page.evaluate(
            "[...document.querySelectorAll('#openpos-tbody tr')]"
            ".filter(tr => tr.classList.contains('m-open')).length")
        assert pos_open >= 1, (
            "mobile position expansion lost on poll re-render")
    finally:
        page.close()
