"""Phase 0: the API server enforces a bearer token and refuses bad origins.

Covers the guarantees the hardening pass is supposed to provide:

* ``/health`` stays public; everything else needs ``Authorization: Bearer``.
* WebSocket clients can present the token either as a bearer header or as the
  ``oli.token.<token>`` subprotocol (browsers cannot set handshake headers),
  and the subprotocol is echoed back.
* A disallowed ``Origin`` is refused for HTTP and WebSocket; loopback origins
  on the server's own port are allowed; a missing ``Origin`` is not a
  cross-site request and proceeds to the token check.
* The token is never logged, and an unset token fails closed.
* ``api_host`` defaults to loopback, and ``--host`` / ``--port`` flags beat a
  ``settings.json`` value that would otherwise win over env vars.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import oli_bot.api_server as api_server
from oli_bot.api import auth as api_auth
from oli_bot.api.__main__ import apply_cli_overrides, build_arg_parser
from oli_bot.config import AppConfig
from oli_bot.sessions import ConversationStore, WorkspaceManager
from oli_bot.settings import DEFAULT_SETTINGS, SettingsManager
from tests.api_auth_helpers import (
    AUTH_HEADER,
    TEST_API_TOKEN,
    WS_SUBPROTOCOL,
    install_test_auth,
)


@pytest.fixture(autouse=True)
def _isolate_token_file(monkeypatch, tmp_path):
    """Never resolve or write a real token under ``~/.config/oli``."""
    monkeypatch.setattr(api_auth, "token_file_path", lambda: tmp_path / "api_token")
    monkeypatch.delenv("OLI_API_TOKEN", raising=False)


class _StubBackend:
    model = "stub-auth"

    async def stream_generate(self, messages, tools=None, max_tokens=None):
        from oli_bot.models import TextChunk

        yield TextChunk("ok")


def _stub_agent():
    from oli_bot.agent import Agent
    from oli_bot.mcp_client import MCPClientManager
    from oli_bot.sessions import Session
    from oli_bot.tools.manager import BuiltinToolManager

    config = AppConfig(_env_file=None, backend="ollama", ollama_model="stub-auth")
    session = Session(workspace=None)
    backend = _StubBackend()
    builtin = BuiltinToolManager(session=session, backend=backend, config=config)
    mcp = MCPClientManager(
        builtin_tools=builtin,
        offline_mode=True,
        config_path="/tmp/opencode/test-mcp-servers.json",
    )
    agent = Agent(role="root", backend=backend, mcp_manager=mcp, config=config)
    agent.set_mode("agent")
    agent._session = session
    return agent


@pytest.fixture
def app(tmp_path):
    """The shared app with a pinned test token and a stub harness on state."""
    application = api_server.app
    if getattr(application.state, "agent", None) is None:
        application.state.agent = _stub_agent()
        application.state.lock = asyncio.Lock()
        application.state.config = AppConfig(_env_file=None, backend="ollama")
        application.state.session_store = ConversationStore(
            sessions_dir=tmp_path / "sessions"
        )
        application.state.session_locks = {}
        application.state.agent_pool = None
        # Isolated managers so these routes never touch ~/.config/oli.
        application.state.workspace_manager = WorkspaceManager(
            data_dir=tmp_path / "workspaces"
        )
    install_test_auth(application)
    return application


@pytest.fixture
def anon(app):
    return TestClient(app)


@pytest.fixture
def client(app):
    return TestClient(app, headers=install_test_auth(app))


def _ws_refusal(client, *args, **kwargs) -> tuple[int, str]:
    """Connect and return the close code/reason instead of raising."""
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(*args, **kwargs):
            pass
    return excinfo.value.code, excinfo.value.reason


# --------------------------------------------------------------------------- #
# HTTP: token required everywhere but /health                                 #
# --------------------------------------------------------------------------- #


def test_health_is_public(anon):
    resp = anon.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/v1/models"),
        ("GET", "/v1/config"),
        ("GET", "/v1/sessions"),
        ("GET", "/v1/profiles"),
        ("GET", "/v1/mcp"),
        ("GET", "/v1/workspace"),
    ],
)
def test_http_routes_require_a_token(anon, method, path):
    resp = anon.request(method, path)
    assert resp.status_code == 401, f"{method} {path} -> {resp.status_code}"
    assert resp.json()["error"]["message"] == "Missing or invalid bearer token"
    assert resp.headers.get("www-authenticate") == "Bearer"


def test_bad_token_is_rejected(anon):
    resp = anon.get("/v1/models", headers={"Authorization": "Bearer nope"})
    assert resp.status_code == 401


def test_malformed_authorization_header_is_rejected(anon):
    for header in ("Basic dXNlcjpwYXNz", "Bearer", "Bearer   ", TEST_API_TOKEN):
        resp = anon.get("/v1/models", headers={"Authorization": header})
        assert resp.status_code == 401, header


def test_good_token_is_accepted(client):
    resp = client.get("/v1/models")
    assert resp.status_code == 200


def test_unset_token_fails_closed(app):
    """An empty token must refuse everything, never mean 'no auth'."""
    saved = app.state.api_token
    app.state.api_token = ""
    try:
        resp = TestClient(app, headers={"Authorization": "Bearer "}).get("/v1/models")
        assert resp.status_code == 401
    finally:
        app.state.api_token = saved


def test_token_is_never_logged(app, caplog):
    """Resolving and enforcing the token must not put it in a log record."""
    with caplog.at_level(logging.DEBUG):
        token, source = api_auth.resolve_api_token()
        api_auth.install_auth_state(app, AppConfig(_env_file=None), token=token)
        TestClient(app, headers={"Authorization": f"Bearer {token}"}).get("/v1/models")
        TestClient(app).get("/v1/models")
    assert source in ("env", "file", "generated", "generated (not persisted)")
    assert token not in caplog.text
    assert TEST_API_TOKEN not in caplog.text


# --------------------------------------------------------------------------- #
# Origin validation                                                           #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "origin,expected",
    [
        (None, True),
        ("http://localhost:9734", True),
        ("http://127.0.0.1:9734", True),
        ("http://[::1]:9734", True),
        ("http://localhost:9999", False),
        # An implicit port means the scheme default (80/443), not the server's.
        ("http://localhost", False),
        ("https://localhost", False),
        ("https://evil.example.com", False),
        ("null", False),
        ("file://", False),
        ("http://localhost.evil.com:9734", False),
        ("http://127.0.0.1.evil.com:9734", False),
    ],
)
def test_origin_allowed_loopback_only(origin, expected):
    assert api_auth.origin_allowed(origin, set(), server_port=9734) is expected


def test_configured_origin_allowlist_is_honoured():
    allowed = api_auth.merge_allowed_origins(
        ["https://ui.example.com/", " https://Other.example.com"]
    )
    assert api_auth.origin_allowed("https://ui.example.com", allowed, server_port=9734)
    assert api_auth.origin_allowed(
        "https://other.example.com", allowed, server_port=9734
    )
    assert not api_auth.origin_allowed(
        "https://evil.example.com", allowed, server_port=9734
    )


def test_disallowed_origin_refused_over_http(anon):
    resp = anon.get(
        "/v1/models",
        headers={**AUTH_HEADER, "Origin": "https://evil.example.com"},
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["message"] == "Origin not allowed"


def test_loopback_origin_accepted_over_http(app):
    client = TestClient(app, headers=install_test_auth(app))
    resp = client.get(
        "/v1/models",
        headers={"Origin": "http://localhost:9734"},
    )
    assert resp.status_code == 200


def test_origin_allowlist_from_settings(app):
    """A configured origin can be allowed without editing code."""
    saved = app.state.allowed_origins
    app.state.allowed_origins = api_auth.merge_allowed_origins(
        ["https://ui.example.com"]
    )
    try:
        client = TestClient(app, headers=install_test_auth(app))
        ok = client.get("/v1/models", headers={"Origin": "https://ui.example.com"})
        bad = client.get("/v1/models", headers={"Origin": "https://evil.example.com"})
        assert ok.status_code == 200
        assert bad.status_code == 403
    finally:
        app.state.allowed_origins = saved


def test_origin_is_checked_before_the_token(app):
    """A cross-origin request is refused even with no token present."""
    resp = TestClient(app).get(
        "/v1/models", headers={"Origin": "https://evil.example.com"}
    )
    assert resp.status_code == 403


# --------------------------------------------------------------------------- #
# WebSocket                                                                   #
# --------------------------------------------------------------------------- #


def test_websocket_without_token_is_closed(anon):
    code, reason = _ws_refusal(anon, "/v1/chat")
    assert code == 1008
    assert reason == "Unauthorized"


def test_websocket_with_bad_token_is_closed(client):
    code, reason = _ws_refusal(
        client, "/v1/chat", headers={"Authorization": "Bearer wrong"}
    )
    assert code == 1008
    assert reason == "Unauthorized"


def test_websocket_accepts_bearer_header(client):
    with client.websocket_connect("/v1/chat", headers=AUTH_HEADER) as ws:
        assert ws.receive_json()["type"] == "connected"


def test_websocket_accepts_token_subprotocol(client):
    """Browsers cannot set handshake headers; the token rides in a subprotocol."""
    with client.websocket_connect("/v1/chat", subprotocols=WS_SUBPROTOCOL) as ws:
        assert ws.receive_json()["type"] == "connected"
        # RFC 6455: the server must select one of the offered subprotocols.
        assert ws.accepted_subprotocol == WS_SUBPROTOCOL[0]


def test_websocket_wrong_subprotocol_token_is_closed(anon):
    code, reason = _ws_refusal(
        anon, "/v1/chat", subprotocols=["oli.token.not-the-token"]
    )
    assert code == 1008
    assert reason == "Unauthorized"


def test_websocket_disallowed_origin_is_closed(app):
    client = TestClient(app, headers=install_test_auth(app))
    code, reason = _ws_refusal(
        client,
        "/v1/chat",
        headers={"Origin": "https://evil.example.com"},
        subprotocols=WS_SUBPROTOCOL,
    )
    assert code == 1008
    assert reason == "Origin not allowed"


def test_websocket_loopback_origin_is_accepted(app):
    client = TestClient(app, headers=install_test_auth(app))
    with client.websocket_connect(
        "/v1/chat",
        headers={"Origin": "http://localhost:9734"},
        subprotocols=WS_SUBPROTOCOL,
    ) as ws:
        assert ws.receive_json()["type"] == "connected"


# --------------------------------------------------------------------------- #
# Token resolution                                                            #
# --------------------------------------------------------------------------- #


def test_env_token_takes_precedence(monkeypatch, tmp_path):
    monkeypatch.setenv("OLI_API_TOKEN", "from-env")
    monkeypatch.setattr(api_auth, "token_file_path", lambda: tmp_path / "api_token")
    token, source = api_auth.resolve_api_token()
    assert (token, source) == ("from-env", "env")


def test_token_file_used_when_env_unset(monkeypatch, tmp_path):
    monkeypatch.delenv("OLI_API_TOKEN", raising=False)
    token_path = tmp_path / "api_token"
    token_path.write_text("from-file\n", encoding="utf-8")
    monkeypatch.setattr(api_auth, "token_file_path", lambda: token_path)
    assert api_auth.resolve_api_token() == ("from-file", "file")


def test_token_is_generated_and_persisted_with_owner_only_mode(monkeypatch, tmp_path):
    monkeypatch.delenv("OLI_API_TOKEN", raising=False)
    token_path = tmp_path / "api_token"
    monkeypatch.setattr(api_auth, "token_file_path", lambda: token_path)
    token, source = api_auth.resolve_api_token()
    assert source == "generated"
    assert len(token) >= 32
    assert token_path.read_text(encoding="utf-8") == token
    assert (token_path.stat().st_mode & 0o777) == 0o600
    # A second call reuses the persisted token instead of rotating it.
    assert api_auth.resolve_api_token() == (token, "file")


def test_tokens_equal_is_false_for_empty_inputs():
    assert api_auth.tokens_equal("", "") is False
    assert api_auth.tokens_equal("", "x") is False
    assert api_auth.tokens_equal("x", "") is False
    assert api_auth.tokens_equal("x", "x") is True


# --------------------------------------------------------------------------- #
# Host defaults and CLI overrides                                             #
# --------------------------------------------------------------------------- #


def test_api_host_defaults_to_loopback():
    assert AppConfig(_env_file=None).api_host == "127.0.0.1"
    assert DEFAULT_SETTINGS["api_server"]["host"] == "127.0.0.1"


def test_settings_round_trip_keeps_allowed_origins(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.get_defaults()
    settings["api_server"]["allowed_origins"] = "https://ui.example.com"
    cfg = mgr.to_appconfig(settings)
    assert cfg.api_allowed_origins == "https://ui.example.com"
    assert mgr.from_appconfig(cfg)["api_server"]["allowed_origins"] == (
        "https://ui.example.com"
    )


def test_cli_host_flag_overrides_settings(tmp_path):
    """settings.json beats env vars; a --host flag must beat settings.json."""
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.get_defaults()
    settings["api_server"]["host"] = "0.0.0.0"
    settings["api_server"]["port"] = 1111
    config = mgr.to_appconfig(settings)

    args = build_arg_parser().parse_args(["--host", "0.0.0.0", "--port", "2222"])
    apply_cli_overrides(config, args)
    assert config.api_host == "0.0.0.0"
    assert config.api_port == 2222


def test_cli_flags_leave_settings_untouched_when_absent(tmp_path):
    mgr = SettingsManager(config_dir=tmp_path)
    settings = mgr.get_defaults()
    settings["api_server"]["host"] = "10.0.0.5"
    settings["api_server"]["port"] = 1111
    config = mgr.to_appconfig(settings)

    apply_cli_overrides(config, build_arg_parser().parse_args([]))
    assert config.api_host == "10.0.0.5"
    assert config.api_port == 1111


def test_auth_state_installed_from_config(app, tmp_path):
    """install_auth_state wires the token, port, and origin allowlist."""
    config = AppConfig(
        _env_file=None, api_port=4321, api_allowed_origins="https://ui.example.com"
    )
    token = api_auth.install_auth_state(app, config, token="explicit-token")
    try:
        assert token == "explicit-token"
        assert app.state.api_port == 4321
        assert app.state.allowed_origins == {"https://ui.example.com"}
    finally:
        install_test_auth(app)
