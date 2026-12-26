"""Bearer-token authentication and Origin validation for the API server.

Every HTTP route except ``/health`` and the ``/v1/chat`` WebSocket require a
token. The token is compared in constant time and never written to a log.

Where the token comes from, in order:

1. ``OLI_API_TOKEN`` in the environment — the way to pin a known token for
   containers, process managers, or scripts (pass it by environment, never on
   the command line, which leaks through ``ps``).
2. ``~/.config/oli/api_token`` (mode ``0600``), read when the env var is unset.
3. Otherwise a fresh random token is generated and written to that file, so a
   manually started ``oli-server`` is usable without configuration. The path is
   reported — the token itself is not.

How a client presents it:

* HTTP — ``Authorization: Bearer <token>``.
* WebSocket — browsers cannot set request headers on a WebSocket handshake, so
  the token rides in the subprotocol list as ``oli.token.<token>``:
  ``new WebSocket(url, ["oli.token." + tok])``. The server echoes that
  subprotocol back, as RFC 6455 requires. Non-browser clients may equally send
  ``Authorization: Bearer`` on the handshake.

Cross-origin requests are refused: an ``Origin`` header that is present and
not allowed is rejected for both HTTP and WebSocket. A request with no
``Origin`` at all (curl, the TUI, the OpenAI SDK) is not a cross-site browser
request, so it is allowed to proceed to the token check. Loopback origins on
the server's own port are always allowed, so a browser UI served from the same
machine keeps working without configuration; anything else must be listed in
``api_server.allowed_origins`` (``OLI_API_ALLOWED_ORIGINS``).
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
from pathlib import Path
from typing import Iterable, Mapping, Optional, Set, Tuple
from urllib.parse import urlparse

from fastapi import HTTPException, WebSocket
from starlette.responses import JSONResponse

from .errors import error_body

logger = logging.getLogger(__name__)

# Subprotocol prefix used to carry the token on a WebSocket handshake.
WS_TOKEN_PREFIX = "oli.token."

# Paths that never require a token (liveness probing only).
PUBLIC_PATHS = frozenset({"/health"})

# Loopback hostnames treated as same-origin for a server bound on port N.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

TOKEN_ENV_VAR = "OLI_API_TOKEN"
TOKEN_FILE_NAME = "api_token"


# --------------------------------------------------------------------------- #
# Token resolution                                                            #
# --------------------------------------------------------------------------- #


def token_file_path() -> Path:
    """Where a generated token is stored: ``~/.config/oli/api_token``."""
    return Path.home() / ".config" / "oli" / TOKEN_FILE_NAME


def _read_token_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as e:
        logger.warning("Could not read API token file %s: %s", path, e)
        return ""


def _write_token_file(path: Path, token: str) -> bool:
    """Persist ``token`` with owner-only permissions. Returns True on success."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, token.encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(path, 0o600)
        return True
    except OSError as e:
        logger.warning("Could not write API token file %s: %s", path, e)
        return False


def resolve_api_token(env: Optional[Mapping[str, str]] = None) -> Tuple[str, str]:
    """Return ``(token, source)`` for this process.

    ``source`` is a short human-readable string (``"env"``, ``"file"`` or
    ``"generated"``) that is safe to log and show in the startup banner. The
    token value itself is never logged.
    """
    environ = os.environ if env is None else env
    env_token = (environ.get(TOKEN_ENV_VAR) or "").strip()
    if env_token:
        return env_token, "env"

    path = token_file_path()
    file_token = _read_token_file(path) if path.exists() else ""
    if file_token:
        return file_token, "file"

    generated = secrets.token_urlsafe(32)
    if _write_token_file(path, generated):
        return generated, "generated"
    # Could not persist: still enforce a token for this process lifetime.
    return generated, "generated (not persisted)"


def tokens_equal(presented: str, expected: str) -> bool:
    """Constant-time comparison — never leak length or prefix via timing."""
    if not presented or not expected:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


def extract_bearer(authorization: Optional[str]) -> Optional[str]:
    """Parse ``Authorization: Bearer <token>``; ``None`` when absent/malformed."""
    if not authorization:
        return None
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


def _ws_offered_subprotocols(websocket: WebSocket) -> list[str]:
    raw = websocket.headers.get("sec-websocket-protocol") or ""
    return [p.strip() for p in raw.split(",") if p.strip()]


def extract_ws_token(websocket: WebSocket) -> Optional[str]:
    """Find the token on a WebSocket handshake.

    Prefers ``Authorization: Bearer`` (non-browser clients) and otherwise looks
    for the ``oli.token.<token>`` subprotocol (browsers).
    """
    bearer = extract_bearer(websocket.headers.get("authorization"))
    if bearer:
        return bearer
    for candidate in _ws_offered_subprotocols(websocket):
        if candidate.startswith(WS_TOKEN_PREFIX):
            return candidate[len(WS_TOKEN_PREFIX) :] or None
    return None


def ws_subprotocol_for(websocket: WebSocket) -> Optional[str]:
    """The subprotocol to echo back when the token came in on it.

    RFC 6455 requires the server to select one of the client's offered
    subprotocols; echoing the token-bearing one is the only valid choice.
    """
    for candidate in _ws_offered_subprotocols(websocket):
        if candidate.startswith(WS_TOKEN_PREFIX):
            return candidate
    return None


# --------------------------------------------------------------------------- #
# Origin validation                                                           #
# --------------------------------------------------------------------------- #


def merge_allowed_origins(configured: Iterable[str]) -> Set[str]:
    """Normalise the configured origin allowlist (exact origin strings)."""
    out: Set[str] = set()
    for entry in configured:
        value = (entry or "").strip().rstrip("/")
        if value:
            out.add(value.lower())
    return out


def _parse_origin(origin: str) -> Tuple[str, Optional[int], str]:
    parsed = urlparse(origin)
    try:
        port = parsed.port
    except ValueError:
        port = None
    return (parsed.hostname or "").lower(), port, (parsed.scheme or "").lower()


def origin_allowed(
    origin: Optional[str],
    allowed_origins: Set[str],
    *,
    server_port: Optional[int] = None,
) -> bool:
    """Decide whether a request carrying ``origin`` may proceed.

    * No ``Origin`` header → allowed (not a cross-site browser request).
    * Exact match in the configured allowlist → allowed.
    * Loopback host on the server's own port over http(s) → allowed, so a
      browser UI served from the same machine keeps working.
    * Anything else → refused.

    A port left implicit in the Origin is resolved to the scheme default
    (80/443), so ``http://localhost`` is *not* treated as same-origin with a
    server listening on 9734.
    """
    if not origin:
        return True
    normalised = origin.strip().rstrip("/").lower()
    if normalised in allowed_origins:
        return True
    host, port, scheme = _parse_origin(normalised)
    if scheme not in ("http", "https"):
        return False
    if host not in _LOOPBACK_HOSTS:
        return False
    if server_port is None:
        return True
    if port is None:
        port = 443 if scheme == "https" else 80
    return port == server_port


# --------------------------------------------------------------------------- #
# Enforcement                                                                 #
# --------------------------------------------------------------------------- #


def authorize_request(
    *,
    origin: Optional[str],
    authorization: Optional[str],
    token: str,
    allowed_origins: Set[str],
    server_port: Optional[int],
) -> Optional[HTTPException]:
    """Return the refusal to send, or ``None`` when the request may proceed.

    Shared by the ASGI middleware and the WebSocket handshake so both enforce
    exactly the same rules. Fails closed: an unset token refuses everything.
    """
    if not origin_allowed(origin, allowed_origins, server_port=server_port):
        return HTTPException(status_code=403, detail="Origin not allowed")
    presented = extract_bearer(authorization)
    if not tokens_equal(presented or "", token):
        return HTTPException(
            status_code=401,
            detail="Missing or invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return None


class ApiAuthMiddleware:
    """ASGI middleware enforcing the bearer token on every non-public route.

    Pure ASGI (not ``BaseHTTPMiddleware``) so it adds no task overhead to SSE
    streaming responses. WebSocket handshakes are authorized in the route
    itself, where the token-bearing subprotocol can be echoed back.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("path") in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return

        state = scope["app"].state
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        refusal = authorize_request(
            origin=headers.get("origin"),
            authorization=headers.get("authorization"),
            token=getattr(state, "api_token", "") or "",
            allowed_origins=getattr(state, "allowed_origins", None) or set(),
            server_port=getattr(state, "api_port", None),
        )
        if refusal is not None:
            response = JSONResponse(
                status_code=refusal.status_code,
                content=error_body(str(refusal.detail)),
                headers=refusal.headers,
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


async def authorize_websocket(websocket: WebSocket) -> bool:
    """Validate a WebSocket handshake, closing the socket when it fails.

    Returns ``True`` when the handshake may proceed; ``False`` after closing,
    in which case the caller must not accept the connection.
    """
    state = websocket.app.state
    origin = websocket.headers.get("origin")
    if not origin_allowed(
        origin,
        getattr(state, "allowed_origins", None) or set(),
        server_port=getattr(state, "api_port", None),
    ):
        await websocket.close(code=1008, reason="Origin not allowed")
        return False
    presented = extract_ws_token(websocket)
    if not tokens_equal(presented or "", getattr(state, "api_token", "") or ""):
        await websocket.close(code=1008, reason="Unauthorized")
        return False
    return True


def bootstrap_auth_state(app) -> str:
    """Set a fail-closed auth state at app creation, before config is loaded.

    Deliberately no filesystem write: importing the API package must not touch
    ``~/.config/oli``. ``install_auth_state()`` replaces these values with the
    settings-resolved ones once the config exists.
    """
    env = os.environ
    token = (env.get(TOKEN_ENV_VAR) or "").strip() or secrets.token_urlsafe(32)
    app.state.api_token = token
    app.state.api_token_source = "env" if env.get(TOKEN_ENV_VAR) else "bootstrap"
    app.state.api_token_path = ""
    try:
        app.state.api_port = int(env.get("OLI_API_PORT", "9734"))
    except ValueError:
        app.state.api_port = 9734
    app.state.allowed_origins = merge_allowed_origins(
        (env.get("OLI_API_ALLOWED_ORIGINS", "") or "").split(",")
    )
    return token


def install_auth_state(app, config, token: Optional[str] = None) -> str:
    """Populate ``app.state`` with the auth/Origin settings; return the token.

    Shared by ``init_state()`` and the server entrypoint so tests and the real
    server see the same shape. Records where the token came from (never the
    token itself) for the startup banner.
    """
    if token is None:
        token, source = resolve_api_token()
    else:
        source = "configured"
    app.state.api_token = token
    app.state.api_token_source = source
    app.state.api_token_path = (
        str(token_file_path()) if source in ("file", "generated") else ""
    )
    app.state.api_port = getattr(config, "api_port", None)
    raw_origins = getattr(config, "api_allowed_origins", "") or ""
    app.state.allowed_origins = merge_allowed_origins(raw_origins.split(","))
    return token


__all__ = [
    "ApiAuthMiddleware",
    "PUBLIC_PATHS",
    "TOKEN_ENV_VAR",
    "WS_TOKEN_PREFIX",
    "authorize_request",
    "authorize_websocket",
    "bootstrap_auth_state",
    "extract_bearer",
    "extract_ws_token",
    "install_auth_state",
    "merge_allowed_origins",
    "origin_allowed",
    "resolve_api_token",
    "token_file_path",
    "tokens_equal",
    "ws_subprotocol_for",
]
