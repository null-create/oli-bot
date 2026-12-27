"""Helpers for authenticating API tests against the bearer-token middleware.

``oli_bot.api.app.create_app()`` enforces a bearer token on every route except
``/health``. Tests that drive the app over ``TestClient`` therefore need to
present one. Importing these helpers installs a fixed token on the app's auth
state and exposes it as headers the test client can send.

WebSocket tests may equally use :data:`WS_SUBPROTOCOL`, mirroring what a
browser client does (browsers cannot set handshake headers).
"""

from __future__ import annotations

TEST_API_TOKEN = "test-api-token-not-a-secret"

AUTH_HEADER = {"Authorization": f"Bearer {TEST_API_TOKEN}"}

WS_SUBPROTOCOL = [f"oli.token.{TEST_API_TOKEN}"]


def install_test_auth(app) -> dict:
    """Pin ``app.state.api_token`` to the test token.

    Returns the headers a ``TestClient`` should send so the caller can write
    ``TestClient(app, headers=install_test_auth(api_server.app))``.
    """
    app.state.api_token = TEST_API_TOKEN
    if getattr(app.state, "api_port", None) is None:
        app.state.api_port = 9734
    if getattr(app.state, "allowed_origins", None) is None:
        app.state.allowed_origins = set()
    return dict(AUTH_HEADER)


def auth_headers(extra: dict | None = None) -> dict:
    """Authenticated request headers, optionally merged with ``extra``."""
    headers = dict(AUTH_HEADER)
    if extra:
        headers.update(extra)
    return headers
