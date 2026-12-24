"""Phase 5: vault signing helpers + dashboard auth (pure unit tests).

Live-client and Flask-app integration tests live in
test_live_auth_integration.py (integration-offline).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.dashboard.auth import resolve_dashboard_auth, validate_dashboard_token
from src.exchanges.hyperliquid_live import normalize_private_key, resolve_private_key


@pytest.mark.unit
def test_normalize_private_key() -> None:
    key = "a" * 64
    assert normalize_private_key(key) == "0x" + key
    assert normalize_private_key("0x" + key) == "0x" + key


@pytest.mark.unit
def test_resolve_private_key_from_env() -> None:
    key = "b" * 64
    with patch.dict(os.environ, {"HYPERLIQUID_PRIVATE_KEY": key}, clear=False):
        resolved = resolve_private_key()
    assert resolved == "0x" + key


@pytest.mark.unit
def test_dashboard_auth_disabled_by_default() -> None:
    cfg = resolve_dashboard_auth({})
    assert cfg.enabled is False
    assert cfg.token is None


@pytest.mark.unit
def test_dashboard_auth_from_password() -> None:
    cfg = resolve_dashboard_auth({"password": "secret-token"})
    assert cfg.enabled is True
    assert cfg.token == "secret-token"


@pytest.mark.unit
def test_validate_dashboard_token() -> None:
    assert validate_dashboard_token("abc", "abc") is True
    assert validate_dashboard_token("wrong", "abc") is False
    assert validate_dashboard_token(None, "abc") is False
    assert validate_dashboard_token("x", None) is True


# ── Hash-neutral deployment switch (DASHBOARD_AUTH_ENABLED, NOT BOT_-prefixed) ──


@pytest.mark.unit
def test_dashboard_auth_env_switch_enables_over_yaml() -> None:
    """DASHBOARD_AUTH_ENABLED=true in .env wins over auth_enabled: false in YAML."""
    with patch.dict(
        os.environ,
        {"DASHBOARD_AUTH_ENABLED": "true", "BOT_DASHBOARD_TOKEN": "env-tok-123"},
        clear=False,
    ):
        cfg = resolve_dashboard_auth({"auth_enabled": False})
    assert cfg.enabled is True
    assert cfg.token == "env-tok-123"


@pytest.mark.unit
def test_dashboard_auth_env_switch_disables_over_yaml() -> None:
    """DASHBOARD_AUTH_ENABLED=false in .env wins over auth_enabled: true in YAML."""
    with patch.dict(os.environ, {"DASHBOARD_AUTH_ENABLED": "false"}, clear=False):
        cfg = resolve_dashboard_auth({"auth_enabled": True, "password": "pw"})
    assert cfg.enabled is False


@pytest.mark.unit
def test_dashboard_auth_env_switch_absent_uses_config() -> None:
    """No env switch → dashboard.auth_enabled / token presence govern."""
    with patch.dict(os.environ, {"DASHBOARD_AUTH_ENABLED": ""}, clear=False):
        assert resolve_dashboard_auth({"auth_enabled": False}).enabled is False
        assert resolve_dashboard_auth({"auth_enabled": True, "token": "t"}).enabled is True


@pytest.mark.unit
def test_dashboard_auth_token_from_env() -> None:
    """BOT_DASHBOARD_TOKEN resolves the token even when YAML has none."""
    with patch.dict(
        os.environ,
        {"DASHBOARD_AUTH_ENABLED": "1", "BOT_DASHBOARD_TOKEN": "env-tok"},
        clear=False,
    ):
        cfg = resolve_dashboard_auth({"auth_enabled": False})
    assert cfg.token == "env-tok"


class TestDashboardAuthEndpoints:
    """Auth-enabled dashboard: REST 401 without token, 200 with, Socket.IO gated."""

    pytestmark = pytest.mark.integration_offline

    def setup_method(self):
        import src.dashboard.web as web

        self._web = web
        self._orig_engine = web._engine
        web._engine = None
        self._token = "test-dashboard-token-123"
        with patch.dict(
            os.environ,
            {"DASHBOARD_AUTH_ENABLED": "true", "BOT_DASHBOARD_TOKEN": self._token},
            clear=False,
        ):
            self.app, self.sio, self._emit = web.create_app(
                {"mode": "paper", "auth_enabled": False}
            )
        self.client = self.app.test_client()

    def teardown_method(self):
        self._web._engine = self._orig_engine

    def test_health_is_exempt(self):
        assert self.client.get("/health").status_code == 200

    _XFF = {"X-Forwarded-For": "203.0.113.9"}  # simulate proxied/tunnel traffic

    def test_api_401_without_token(self):
        assert self.client.get("/api/status", headers=self._XFF).status_code == 401

    def test_api_401_with_wrong_token(self):
        r = self.client.get("/api/status", headers={**self._XFF, "X-Dashboard-Token": "wrong"})
        assert r.status_code == 401

    def test_api_200_with_header_token(self):
        r = self.client.get("/api/status", headers={"X-Dashboard-Token": self._token})
        assert r.status_code == 200

    def test_api_200_with_bearer_token(self):
        r = self.client.get(
            "/api/status", headers={"X-Dashboard-Token": f"Bearer {self._token}"}
        )
        assert r.status_code == 200

    def test_api_200_with_query_token(self):
        r = self.client.get(f"/api/status?token={self._token}")
        assert r.status_code == 200

    def test_auth_check_post_valid_token(self):
        r = self.client.post("/api/auth/check", json={"token": self._token}, headers=self._XFF)
        assert r.status_code == 200
        assert r.get_json() == {"ok": True, "auth_required": True}

    def test_auth_check_post_invalid_token(self):
        r = self.client.post("/api/auth/check", json={"token": "nope"}, headers=self._XFF)
        assert r.status_code == 401

    # ── Socket.IO connect gate ──
    #
    # NOTE: flask-socketio 5.5.1's ``test_client`` cannot run against Flask 3.1
    # (it does ``ctx.session = ...`` but ``RequestContext.session`` lost its
    # setter). The runtime WSGI path is unaffected; the gate is exercised via
    # the module-level ``_socket_connect_auth`` the runtime actually calls.

    def test_socketio_connect_rejects_missing_token(self):
        from src.dashboard.web import _socket_connect_auth

        with self.app.test_request_context("/socket.io"):
            assert _socket_connect_auth(None, True, self._token) is False

    def test_socketio_connect_rejects_wrong_token(self):
        from src.dashboard.web import _socket_connect_auth

        with self.app.test_request_context("/socket.io"):
            assert _socket_connect_auth({"token": "wrong"}, True, self._token) is False

    def test_socketio_connect_accepts_valid_token(self):
        from src.dashboard.web import _socket_connect_auth

        assert _socket_connect_auth({"token": self._token}, True, self._token) is None

    def test_socketio_connect_accepts_query_token(self):
        from src.dashboard.web import _socket_connect_auth

        with self.app.test_request_context(f"/socket.io?token={self._token}"):
            assert _socket_connect_auth(None, True, self._token) is None

    # ── loopback is not trusted: token required for every peer ──
    #
    # The TCP relay reaches the backend from 127.0.0.1, so "local peer"
    # cannot separate host-admin from relayed traffic — with auth on,
    # everyone presents a token.

    def test_direct_local_request_requires_token(self):
        r = self.client.get("/api/status")
        assert r.status_code == 401  # loopback without token is gated too
        r = self.client.get("/api/status", headers={"X-Dashboard-Token": self._token})
        assert r.status_code == 200

    def test_proxied_request_without_token_still_401(self):
        r = self.client.get(
            "/api/status",
            headers={"X-Forwarded-For": "203.0.113.9"},
        )
        assert r.status_code == 401

    def test_auth_check_requires_token_for_local(self):
        assert self.client.get("/api/auth/check").status_code == 401
        r = self.client.get(
            "/api/auth/check", headers={"X-Dashboard-Token": self._token}
        )
        assert r.get_json() == {"ok": True, "auth_required": True}

    def test_index_shows_gate_for_local(self):
        r = self.client.get("/")
        assert r.status_code == 200
        assert b"const AUTH_REQUIRED = true" in r.data

    def test_index_shows_gate_for_proxied(self):
        r = self.client.get("/", headers={"X-Forwarded-For": "203.0.113.9"})
        assert r.status_code == 200
        assert b"const AUTH_REQUIRED = true" in r.data

    def test_socketio_connect_rejects_direct_local_without_token(self):
        from src.dashboard.web import _socket_connect_auth

        with self.app.test_request_context(
            "/socket.io", environ_overrides={"REMOTE_ADDR": "127.0.0.1"}
        ):
            assert _socket_connect_auth(None, True, self._token) is False
            assert (
                _socket_connect_auth({"token": self._token}, True, self._token)
                is None
            )

    def test_socketio_connect_proxied_still_rejected(self):
        from src.dashboard.web import _socket_connect_auth

        with self.app.test_request_context(
            "/socket.io",
            environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
            headers={"X-Forwarded-For": "203.0.113.9"},
        ):
            assert _socket_connect_auth(None, True, self._token) is False

    def test_socketio_connect_gate_not_clobbered_by_later_registration(self):
        """Regression guard: the connect handler registered on the namespace
        must still reject without a token. A second @socketio.on("connect")
        registration used to silently overwrite the auth gate, leaving the
        WebSocket wide open."""
        registered = self.sio.server.handlers["/"]["connect"]
        gate = getattr(registered, "__wrapped__", None)
        assert gate is not None, "registered connect handler is not a wrapped gate"
        with self.app.test_request_context("/socket.io"):
            assert gate(auth=None) is False


class TestDashboardAuthDisabledSocketIO:
    """With auth disabled, the connect gate must accept without a token."""

    pytestmark = pytest.mark.integration_offline

    def setup_method(self):
        import src.dashboard.web as web

        self._web = web
        self._orig_engine = web._engine
        web._engine = None
        with patch.dict(os.environ, {"DASHBOARD_AUTH_ENABLED": ""}, clear=False):
            self.app, self.sio, _ = web.create_app(
                {"mode": "paper", "auth_enabled": False}
            )
        self.client = self.app.test_client()

    def teardown_method(self):
        self._web._engine = self._orig_engine

    def test_socketio_connect_accepts_without_token(self):
        from src.dashboard.web import _socket_connect_auth

        with self.app.test_request_context("/socket.io"):
            assert _socket_connect_auth(None, False, None) is None
        registered = self.sio.server.handlers["/"]["connect"]
        gate = getattr(registered, "__wrapped__", None)
        assert gate is not None
        with self.app.test_request_context("/socket.io"):
            assert gate(auth=None) is None


class TestDashboardRateLimit:
    """Per-IP rate limiting on REST endpoints (brute-force mitigation)."""

    pytestmark = pytest.mark.integration_offline

    def setup_method(self):
        import src.dashboard.web as web

        self._web = web
        self._orig_engine = web._engine
        web._engine = None
        self.app, self.sio, _ = web.create_app(
            {"mode": "paper", "dashboard": {"rate_limit_per_min": 5}}
        )
        self.client = self.app.test_client()

    def teardown_method(self):
        self._web._engine = self._orig_engine

    def test_returns_429_after_limit(self):
        for _ in range(5):
            assert self.client.get("/api/status").status_code == 200
        r = self.client.get("/api/status")
        assert r.status_code == 429
        assert r.headers.get("Retry-After") == "60"

    def test_limit_is_per_ip(self):
        for _ in range(6):
            self.client.get("/api/status")
        # a different client IP is unaffected
        r = self.client.get("/api/status", environ_overrides={"REMOTE_ADDR": "203.0.113.9"})
        assert r.status_code == 200

    def test_forwarded_for_keys_proxied_visitors_separately(self):
        """Tunneled traffic arrives as loopback; XFF must key each visitor."""
        for _ in range(5):
            assert self.client.get(
                "/api/status", headers={"X-Forwarded-For": "203.0.113.10"}
            ).status_code == 200
        # same forwarded IP exhausts its own bucket
        r = self.client.get("/api/status", headers={"X-Forwarded-For": "203.0.113.10"})
        assert r.status_code == 429
        # a different forwarded visitor is unaffected
        r = self.client.get("/api/status", headers={"X-Forwarded-For": "198.51.100.7"})
        assert r.status_code == 200
        # loopback without the header keeps its own bucket too
        r = self.client.get("/api/status")
        assert r.status_code == 200

    def test_socketio_and_static_exempt_from_limit(self):
        """Socket.IO transport + static assets never consume the budget."""
        for _ in range(6):
            self.client.get("/socket.io/")
            self.client.get("/static/nonexistent.css")
        # budget untouched: api call still allowed
        assert self.client.get("/api/status").status_code == 200

    def test_health_is_counted_like_other_rest_endpoints(self):
        """Rate limit is uniform across REST endpoints (incl. /health)."""
        for _ in range(5):
            assert self.client.get("/health").status_code == 200
        assert self.client.get("/health").status_code == 429

    def test_auth_check_endpoint_also_limited(self):
        for _ in range(5):
            self.client.post("/api/auth/check", json={"token": "x"})
        assert self.client.post("/api/auth/check", json={"token": "x"}).status_code == 429

    def test_rate_limiter_counts_failed_auth_attempts(self):
        """Brute-force vector: wrong-token requests must consume budget."""
        app, _, _ = self._web.create_app(
            {"mode": "paper", "auth_enabled": True, "token": "sekrit",
             "dashboard": {"rate_limit_per_min": 5}}
        )
        client = app.test_client()
        xff = {"X-Forwarded-For": "203.0.113.9"}  # proxied traffic stays gated
        for _ in range(5):
            assert client.get("/api/status", headers={**xff, "X-Dashboard-Token": "wrong"}).status_code == 401
        r = client.get("/api/status", headers={**xff, "X-Dashboard-Token": "wrong"})
        assert r.status_code == 429

    def test_window_resets_after_minute(self, monkeypatch):
        fake = {"now": 1_000_000.0}
        monkeypatch.setattr(self._web.time, "time", lambda: fake["now"])
        for _ in range(5):
            self.client.get("/api/status")
        assert self.client.get("/api/status").status_code == 429
        fake["now"] += 61.0
        assert self.client.get("/api/status").status_code == 200

    def test_default_limit_applied_when_unconfigured(self):
        app, _, _ = self._web.create_app({"mode": "paper"})
        client = app.test_client()
        for _ in range(600):
            assert client.get("/api/status").status_code == 200
        assert client.get("/api/status").status_code == 429

    def test_default_global_limit_accommodates_single_tab_polling(self):
        """Regression for the tailscale-serve lockout: one degraded tab
        polls ~95 REST req/min (fallback endpoints while the socket is
        down). The default cap must never false-positive on that."""
        app, _, _ = self._web.create_app({"mode": "paper"})
        client = app.test_client()
        endpoints = [
            "/api/status", "/api/portfolio", "/api/topbar",
            "/api/paper_trades_feed", "/api/trades", "/api/positions",
            "/api/decision_feed",
        ]
        # one minute of a socket-disconnected tab: 7 endpoints x 12 polls
        for _ in range(12):
            for ep in endpoints:
                assert client.get(ep).status_code != 429, ep

    def test_auth_check_endpoint_has_stricter_default_budget(self):
        """Token-guessing surface stays tight even with the raised global
        cap: 20/min default, and regular endpoints are unaffected."""
        app, _, _ = self._web.create_app({"mode": "paper"})
        client = app.test_client()
        for _ in range(20):
            assert client.post("/api/auth/check", json={"token": "x"}).status_code != 429
        assert client.post("/api/auth/check", json={"token": "x"}).status_code == 429
        # the global budget is independent — normal REST still works
        assert client.get("/api/status").status_code == 200

    def test_auth_check_budget_configurable(self):
        app, _, _ = self._web.create_app(
            {"mode": "paper", "dashboard": {"auth_rate_limit_per_min": 3,
                                            "rate_limit_per_min": 600}}
        )
        client = app.test_client()
        for _ in range(3):
            client.post("/api/auth/check", json={"token": "x"})
        assert client.post("/api/auth/check", json={"token": "x"}).status_code == 429
        assert client.get("/api/status").status_code == 200

    def test_auth_check_counts_against_both_budgets(self):
        """With a tight global cap, auth-check requests still consume the
        global budget — the strict endpoint budget is additive, not a
        bypass."""
        for _ in range(5):
            self.client.post("/api/auth/check", json={"token": "x"})
        # global cap of 5 is exhausted by auth-check traffic alone
        assert self.client.get("/api/status").status_code == 429


class TestDashboardSocketIOIntegration:
    """Real python-socketio client against the dashboard server in a thread.

    This is the true runtime path: flask-socketio 5.6.1 (session fix for
    Flask >= 3.1.3) + WSGI server + a real ``socketio.Client``. Earlier
    tests exercised the gate via the module-level helper because
    flask-socketio 5.5.1's ``ctx.session`` setter crash broke both the
    test_client AND the real runtime — the integration test below is the
    regression guard that the server actually accepts/rejects on the wire.
    """

    pytestmark = pytest.mark.integration_offline

    def setup_method(self):
        import socket
        import threading
        import time

        import socketio as sio_client

        import src.dashboard.web as web

        self._web = web
        self._orig_engine = web._engine
        web._engine = None
        self._threads: list = []
        self._sio = None
        self._token = "integ-token-abc-123"

        # Pick a free loopback port, then hand it to the server thread.
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self._port = sock.getsockname()[1]
        sock.close()

        with patch.dict(
            os.environ,
            {"DASHBOARD_AUTH_ENABLED": "true", "BOT_DASHBOARD_TOKEN": self._token},
            clear=False,
        ):
            self.app, self.sio, _ = web.create_app(
                {"mode": "paper", "auth_enabled": False}
            )

        def _serve():
            try:
                self.sio.run(
                    self.app,
                    host="127.0.0.1",
                    port=self._port,
                    use_reloader=False,
                    allow_unsafe_werkzeug=True,
                    debug=False,
                    log_output=False,
                )
            except Exception:
                pass

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        self._threads.append(t)
        self._wait_until_ready(time)
        self._client_cls = sio_client.Client

    def teardown_method(self):
        if self._sio is not None:
            try:
                self._sio.stop()
            except Exception:
                pass
        self._web._engine = self._orig_engine

    def _wait_until_ready(self, time_mod, timeout: float = 10.0) -> None:
        import urllib.request

        deadline = time_mod.time() + timeout
        while time_mod.time() < deadline:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self._port}/health", timeout=1.0
                ) as r:
                    if r.status == 200:
                        return
            except Exception:
                time_mod.sleep(0.1)
        raise AssertionError("dashboard server did not become ready")

    def _url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    def _connect(self, auth=None, token_query: bool = False, headers=None):
        c = self._client_cls(logger=False, engineio_logger=False)
        url = self._url()
        if token_query:
            url += f"?token={self._token}"
        c.connect(url, auth=auth, headers=headers, wait_timeout=5.0, transports=["polling"])
        return c

    def test_without_token_is_rejected(self):
        import socketio.exceptions

        with pytest.raises(socketio.exceptions.ConnectionError):
            self._connect(auth=None, headers={"X-Forwarded-For": "203.0.113.9"})

    def test_with_wrong_token_is_rejected(self):
        import socketio.exceptions

        with pytest.raises(socketio.exceptions.ConnectionError):
            self._connect(
                auth={"token": "wrong-token"},
                headers={"X-Forwarded-For": "203.0.113.9"},
            )

    def test_with_valid_token_is_accepted(self):
        c = self._connect(auth={"token": self._token})
        try:
            assert c.connected is True
        finally:
            c.disconnect()

    def test_with_valid_token_in_query_string_is_accepted(self):
        c = self._connect(auth=None, token_query=True)
        try:
            assert c.connected is True
        finally:
            c.disconnect()


class TestDashboardSocketIOIntegrationAuthDisabled:
    """Auth OFF: the real server accepts a token-less connection."""

    pytestmark = pytest.mark.integration_offline

    def setup_method(self):
        import socket
        import threading
        import time

        import socketio as sio_client

        import src.dashboard.web as web

        self._web = web
        self._orig_engine = web._engine
        web._engine = None
        self._sio = None
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self._port = sock.getsockname()[1]
        sock.close()

        with patch.dict(os.environ, {"DASHBOARD_AUTH_ENABLED": ""}, clear=False):
            self.app, self.sio, _ = web.create_app(
                {"mode": "paper", "auth_enabled": False}
            )

        def _serve():
            try:
                self.sio.run(
                    self.app,
                    host="127.0.0.1",
                    port=self._port,
                    use_reloader=False,
                    allow_unsafe_werkzeug=True,
                    debug=False,
                    log_output=False,
                )
            except Exception:
                pass

        threading.Thread(target=_serve, daemon=True).start()
        deadline = time.time() + 10.0
        import urllib.request

        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self._port}/health", timeout=1.0
                ) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise AssertionError("dashboard server did not become ready")
        self._client_cls = sio_client.Client

    def teardown_method(self):
        if self._sio is not None:
            try:
                self._sio.stop()
            except Exception:
                pass
        self._web._engine = self._orig_engine

    def test_accepts_without_token_when_auth_disabled(self):
        c = self._client_cls(logger=False, engineio_logger=False)
        c.connect(
            self._url(), wait_timeout=5.0, transports=["polling"]
        )
        try:
            assert c.connected is True
        finally:
            c.disconnect()

    def _url(self) -> str:
        return f"http://127.0.0.1:{self._port}"


@pytest.mark.unit
def test_cors_origins_extended_from_env() -> None:
    """DASHBOARD_CORS_ORIGINS adds origins (e.g. public tunnel domain) without
    dropping the localhost defaults. Browsers on the tunnel domain send
    Origin=<tunnel> — without this, Socket.IO rejects every handshake and the
    public dashboard stays OFFLINE."""
    import src.dashboard.web as web

    with patch.dict(
        os.environ,
        {"DASHBOARD_CORS_ORIGINS": "https://tunnel.example.dev, https://other.example.dev"},
        clear=False,
    ):
        _app, sio, _emit = web.create_app({"mode": "paper"})
    origins = sio.server.eio.cors_allowed_origins
    assert "http://localhost:5000" in origins
    assert "http://127.0.0.1:5000" in origins
    assert "https://tunnel.example.dev" in origins
    assert "https://other.example.dev" in origins


if __name__ == "__main__":
    test_normalize_private_key()
    test_resolve_private_key_from_env()
    test_dashboard_auth_disabled_by_default()
    test_dashboard_auth_from_password()
    test_validate_dashboard_token()
    test_dashboard_auth_env_switch_enables_over_yaml()
    test_dashboard_auth_env_switch_disables_over_yaml()
    test_dashboard_auth_env_switch_absent_uses_config()
    test_dashboard_auth_token_from_env()
    print("All dashboard auth tests passed.")
