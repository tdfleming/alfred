"""Loopback-only uvicorn entrypoint for the Alfred sidecar server (alfred-server)."""

from __future__ import annotations

import argparse
import logging
import os
import re
import secrets
import sys
from pathlib import Path

import uvicorn

from alfred.config import load_settings
from alfred.paths import add_usual_tool_folders
from alfred.server.api import create_app

logger = logging.getLogger(__name__)

LOOPBACK_HOST = "127.0.0.1"
_TOKEN_QUERY_RE = re.compile(r"(token=)[^&\s\"']+")


class _RedactTokenFilter(logging.Filter):
    """Mask ?token=<value> query parameters in uvicorn log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            return True
        redacted = _TOKEN_QUERY_RE.sub(r"\1[REDACTED]", rendered)
        if redacted != rendered:
            record.msg = redacted
            record.args = ()
        return True


def _install_token_redaction_filter() -> None:
    for logger_name in ("uvicorn.error", "uvicorn.access"):
        uv_logger = logging.getLogger(logger_name)
        if not any(isinstance(f, _RedactTokenFilter) for f in uv_logger.filters):
            uv_logger.addFilter(_RedactTokenFilter())


def validate_loopback_host(host: str) -> str:
    """Strictly enforce loopback binding to 127.0.0.1."""
    cleaned = host.strip()
    if cleaned != LOOPBACK_HOST:
        raise ValueError(
            f"Refusing to bind alfred-server to non-loopback host {host!r}; only {LOOPBACK_HOST!r} is allowed."
        )
    return LOOPBACK_HOST


def resolve_auth_token(env_token: str | None = None) -> str:
    """Read ALFRED_AUTH_TOKEN or generate an ephemeral token with a warning for dev mode.

    The variable is removed from the environment so that coding agents, MCP servers, and shell
    commands cannot inherit it and approve their own confirmations through the API.
    """
    inherited = os.environ.pop("ALFRED_AUTH_TOKEN", "")
    token = (env_token if env_token is not None else inherited).strip()
    if token:
        return token
    generated = secrets.token_urlsafe(32)
    logger.warning(
        "ALFRED_AUTH_TOKEN is unset; generated an ephemeral bearer token for this dev session."
    )
    return generated


def read_token_from_stdin() -> str:
    """Read the auth token from a pipe, then detach from it.

    Other programs run by the same user can read a process's original environment and arguments,
    even after it has changed them, but not what it was sent through a pipe.
    """
    token = sys.stdin.readline().strip()
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, sys.stdin.fileno())
    os.close(null)
    return token


def build_uvicorn_config(app: object, host: str, port: int) -> uvicorn.Config:
    """Build a loopback uvicorn Config with access logging disabled to avoid leaking WS tokens."""
    validated_host = validate_loopback_host(host)
    _install_token_redaction_filter()
    return uvicorn.Config(
        app,  # type: ignore[arg-type]
        host=validated_host,
        port=int(port),
        log_level="info",
        access_log=False,
    )


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run the Alfred FastAPI sidecar server on 127.0.0.1."""
    add_usual_tool_folders()
    parser = argparse.ArgumentParser(description="Alfred FastAPI sidecar server")
    parser.add_argument(
        "--host",
        type=str,
        default=LOOPBACK_HOST,
        help="Bind host (must be strictly 127.0.0.1)",
    )
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--config", type=str, default=None, help="Path to settings.yaml")
    parser.add_argument(
        "--no-voice",
        action="store_true",
        help="Start server without initializing local voice audio capture",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Replace a server that stopped, keeping voice off if it was off",
    )
    parser.add_argument(
        "--token-stdin",
        action="store_true",
        help="Read the auth token from standard input instead of ALFRED_AUTH_TOKEN",
    )
    args = parser.parse_args(argv)

    try:
        host = validate_loopback_host(args.host)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    settings = load_settings(Path(args.config) if args.config else None)
    if args.token_stdin:
        auth_token = read_token_from_stdin()
        if not auth_token:
            print("No auth token was received on standard input.", file=sys.stderr)
            return 2
    else:
        auth_token = resolve_auth_token()
    app = create_app(
        settings, auth_token=auth_token, start_voice=not args.no_voice, resume=args.resume
    )

    config = build_uvicorn_config(app, host=host, port=int(args.port))
    server = uvicorn.Server(config)
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
