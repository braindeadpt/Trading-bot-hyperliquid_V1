"""Shared pytest configuration for the tests/ package."""
import pytest

_SUITE_MARKERS = {"unit", "integration_offline", "network", "testnet_live"}


@pytest.fixture(autouse=True)
def _no_real_alert_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block real alert transports for every test.

    Alert paths (watchdog verdicts, engine alerts) resolve real Telegram /
    Discord credentials from config + .env — without this guard a CI run
    fires live notifications carrying synthetic fixture data. Stubbing the
    two HTTP transports keeps message composition testable via ``send()``
    while making real sends impossible.
    """
    from src.alerts.notifier import AlertNotifier

    async def _noop(self, message):  # noqa: ANN001, ANN202
        return None

    monkeypatch.setattr(AlertNotifier, "_send_telegram", _noop)
    monkeypatch.setattr(AlertNotifier, "_send_discord", _noop)


@pytest.fixture(autouse=True, scope="module")
def _no_dashboard_emitter_threads():
    """Keep dashboard tests synchronous and isolated on Windows.

    ``create_app`` starts a daemon ``DashboardEmitter`` thread for production.
    In pytest those threads outlive their test module, keep following the
    global ``web._engine`` into later fixtures, and can hold thread-local
    SQLite handles open inside temporary directories (WinError 32 on
    cleanup). No dashboard test asserts the background push loop itself —
    endpoint/socket tests drive the app explicitly — so the autouse fixture
    disables only the thread start, leaving the emitter object and its emit
    methods intact for direct unit tests.
    """
    from unittest.mock import patch

    with patch("src.dashboard.web.DashboardEmitter.start", lambda self: None):
        yield


def pytest_collection_modifyitems(config: pytest.Config, items: list) -> None:
    """Fail collection if any test item lacks a required suite marker.

    CI filters tests via ``-m "unit or integration_offline"``. A test file that
    forgets to set one of the four suite markers (unit / integration_offline /
    network / testnet_live) would be silently skipped by that filter instead of
    running or failing loudly. Catch that here at collection time.
    """
    unmarked = [
        item.nodeid
        for item in items
        if not _SUITE_MARKERS.intersection(m.name for m in item.iter_markers())
    ]
    if unmarked:
        listing = "\n".join(f"  - {nodeid}" for nodeid in unmarked)
        raise pytest.UsageError(
            "The following test items are missing a required suite marker "
            f"({', '.join(sorted(_SUITE_MARKERS))}):\n{listing}"
        )
