"""Entry point for ``python -m oli_bot.api`` and the ``oli-server`` script."""

import argparse
import logging
import random
from typing import Optional, Sequence

from art import text2art

from ..logger import setup_logging
from ..taglines import TAGLINES
from .app import create_app, init_state

logger = logging.getLogger(__name__)


def build_arg_parser() -> argparse.ArgumentParser:
    """CLI flags for ``oli-server``.

    ``--host`` / ``--port`` override ``settings.json`` deliberately: the file
    takes precedence over ``OLI_*`` env vars (see ``SettingsManager.load``), so
    an env var cannot re-point a container's bind address when a
    volume-mounted ``settings.json`` says otherwise. A flag is the only
    override guaranteed to win.
    """
    parser = argparse.ArgumentParser(
        prog="oli-server", description="oli — OpenAI-compatible API server"
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind address (overrides settings.json / OLI_API_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Listen port (overrides settings.json / OLI_API_PORT)",
    )
    parser.add_argument("--model", default=None, help="Model (overrides settings)")
    parser.add_argument(
        "--url", default=None, help="Backend URL (overrides settings and saved hosts)"
    )
    parser.add_argument(
        "--profile", default=None, help="Agent profile (overrides settings)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview destructive actions without executing them",
    )
    parser.add_argument("--offline", action="store_true", help="Enable offline mode")
    parser.add_argument(
        "--no-offline", action="store_true", help="Disable offline mode"
    )
    parser.add_argument(
        "--use-pool", action="store_true", help="Enable configured agent pooling"
    )
    return parser


def apply_cli_overrides(config, args: argparse.Namespace) -> None:
    """Apply parsed CLI flags onto a resolved ``AppConfig`` in place."""
    if getattr(args, "host", None) is not None:
        config.api_host = args.host
    if getattr(args, "port", None) is not None:
        config.api_port = args.port
    if getattr(args, "model", None) is not None:
        config.openai_model = args.model
        config.ollama_model = args.model
        config.huggingface_model = args.model
        config.transformers_model = args.model
    if getattr(args, "url", None) is not None:
        config.ollama_base_url = args.url
        config.openai_base_url = args.url
        config.huggingface_base_url = args.url
    if getattr(args, "profile", None) is not None:
        config.api_profile = args.profile
    if getattr(args, "dry_run", False):
        config.dry_run = True
    if getattr(args, "offline", False):
        config.offline_mode = True
    if getattr(args, "no_offline", False):
        config.offline_mode = False
    if getattr(args, "use_pool", False):
        config.use_agent_pool = True


def _print_banner(
    backend: str,
    model: str,
    mode: str,
    profile: str,
    pool: str,
    host: str,
    port: int,
    auth: str = "",
) -> None:
    """Print a startup banner with ASCII art logo and server config."""
    tagline = random.choice(TAGLINES)
    url = f"http://{host}:{port}"

    info_rows = [
        ("backend", backend),
        ("model", model),
        ("mode", mode),
        ("profile", profile),
        ("pool", pool),
        ("url", url),
    ]
    if auth:
        info_rows.append(("auth", auth))

    key_w = max(len(k) for k, _ in info_rows)

    print()
    print(text2art("oli", font="tarty1").rstrip())
    print("  The API Server\n")
    for key, val in info_rows:
        print(f"  {key:<{key_w}}  {val}")
    print(f"\n  {tagline}")
    print()


def _auth_banner_text(app) -> str:
    """Describe where the bearer token came from without revealing it."""
    source = getattr(app.state, "api_token_source", "") or "configured"
    if source == "env":
        return "bearer token from OLI_API_TOKEN"
    if source == "file":
        path = getattr(app.state, "api_token_path", "")
        return f"bearer token from {path}" if path else "bearer token from token file"
    return "bearer token generated (stored in the api_token file)"


def _is_loopback_host(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1", "[::1]")


def main(argv: Optional[Sequence[str]] = None) -> None:
    import uvicorn

    args = build_arg_parser().parse_args(argv)

    from ..settings import SettingsManager

    settings = SettingsManager()
    config = settings.to_appconfig(settings.load())
    apply_cli_overrides(config, args)
    app = create_app()
    init_state(app, config=config, model=args.model, base_url=args.url)
    # Re-derive the port the Origin check compares against after a --port
    # override, so a browser on that port is still treated as same-origin.
    app.state.api_port = app.state.config.api_port

    setup_logging(log_path=app.state.config.log_file)

    config = app.state.config
    backend = config.backend
    model = str(app.state.agent.backend.model or "(default)")
    mode = app.state.agent.mode
    profile = app.state.agent.profile_name
    host = config.api_host
    port = config.api_port

    pool_state = app.state.agent_pool
    if pool_state is None:
        pool_status = "off"
    elif pool_state.has_agents():
        pool_status = ", ".join(
            f"{p}: {', '.join(pool_state.list_agents(p))}"
            for p in pool_state.agent_pool
        )
    else:
        pool_status = "ENABLED BUT EMPTY — agents.yaml not found"

    _print_banner(
        backend,
        model,
        mode,
        profile,
        pool_status,
        host,
        port,
        auth=_auth_banner_text(app),
    )

    if not _is_loopback_host(host):
        message = (
            f"listening on {host}:{port} — reachable from other machines. "
            "Every route requires the bearer token; keep it secret."
        )
        logger.warning(message)
        print(f"  WARNING: {message}\n")

    logger.info(
        "starting api server host=%s port=%s backend=%s model=%s mode=%s profile=%s",
        host,
        port,
        backend,
        model,
        mode,
        profile,
    )
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="info",
        # Base64 file/image attachments ride inside the chat WebSocket frame;
        # the default 16 MiB frame cap is too small for larger uploads.
        ws_max_size=64 * 1024 * 1024,
    )


if __name__ == "__main__":
    main()
