"""Protect the OAuth and MCP routes used by a Desktop session."""

from collections.abc import Iterable, Sequence

import uvicorn
from fastmcp import FastMCP
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

LOOPBACK = "127.0.0.1"
MCP_PATH = "/mcp"
ALLOWED_OAUTH_PATHS: frozenset[str] = frozenset(
    {
        MCP_PATH,
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/openid-configuration",
        "/authorize",
        "/oauth/consent",
        "/token",
        "/register",
        "/revoke",
    }
)

__all__ = [
    "ALLOWED_OAUTH_PATHS",
    "LOOPBACK",
    "MCP_PATH",
    "build_ngrok_policy",
    "run_oauth_session",
]


def _validate_canonical_path(path: str) -> str:
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError(f"Path must start with '/': {path!r}")
    if any(ch.isspace() for ch in path) or any(
        marker in path for marker in ("'", '"', "?", "#", "%", "\\", "//")
    ):
        raise ValueError(f"Path is not canonical: {path!r}")
    if any(segment in (".", "..") for segment in path.split("/")):
        raise ValueError(f"Path must not contain dot segments: {path!r}")
    if len(path) > 1 and path.endswith("/"):
        raise ValueError(f"Path must not have a trailing slash: {path!r}")
    return path


def build_ngrok_policy(allowed_paths: Sequence[str] | None = None) -> dict:
    """Reject requests outside the canonical OAuth and MCP paths at ngrok."""
    if allowed_paths is None:
        paths = sorted(ALLOWED_OAUTH_PATHS)
    else:
        if not allowed_paths:
            raise ValueError("Expected at least one allowed path.")
        paths = sorted({_validate_canonical_path(path) for path in allowed_paths})

    quoted_paths = ", ".join(f"'{path}'" for path in paths)
    return {
        "on_http_request": [
            {
                "expressions": [f"!(req.url.raw_path in [{quoted_paths}])"],
                "actions": [
                    {
                        "type": "custom-response",
                        "config": {"status_code": 404, "body": "Not Found"},
                    }
                ],
            }
        ]
    }


class _AllowedPaths:
    """Guard raw URL path bytes before Starlette routing and redirects."""

    def __init__(self, app: ASGIApp, allowed_paths: Iterable[str]) -> None:
        self.app = app
        self._allowed_paths = frozenset(
            _validate_canonical_path(path).encode("ascii") for path in allowed_paths
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            raw_path = scope.get("raw_path", b"")
            if not isinstance(raw_path, bytes):
                raw_path = b""
            path_only = raw_path.partition(b"?")[0]
            if path_only not in self._allowed_paths:
                await Response("Not Found", status_code=404)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def run_oauth_session(
    app: FastMCP, *, port: int, public_domain: str | None
) -> None:
    """Run the OAuth-protected FastMCP app on loopback behind the path allowlist."""
    allowed_hosts = [LOOPBACK, public_domain] if public_domain else [LOOPBACK]
    allowed_origins = (
        [
            f"https://{public_domain}",
            "https://gemini.google.com",
            "https://*.google.com",
            "https://*.googleusercontent.com",
        ]
        if public_domain
        else []
    )
    http_app = app.http_app(
        path=MCP_PATH,
        transport="streamable-http",
        host_origin_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )
    http_app.debug = False
    uvicorn.run(
        _AllowedPaths(http_app, ALLOWED_OAUTH_PATHS),
        host=LOOPBACK,
        port=port,
        access_log=False,
        lifespan="on",
        timeout_graceful_shutdown=2,
        ws="none",
    )
