"""Tests for OAuth tunnel policy, _AllowedPaths ASGI guard, and oauth_mcp_ready."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest
import uvicorn
from fastmcp import FastMCP

from live_repo_mcp._desktop_processes import oauth_mcp_ready
from live_repo_mcp.auth import LiveRepoOAuthProvider
from live_repo_mcp.tunnel import (
    ALLOWED_OAUTH_PATHS,
    LOOPBACK,
    MCP_PATH,
    _AllowedPaths,
    build_ngrok_policy,
    run_oauth_session,
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        return int(sock.getsockname()[1])


@contextmanager
def _run_uvicorn(asgi_app, port: int, *, lifespan: str = "on") -> Iterator[None]:
    config = uvicorn.Config(
        asgi_app,
        host=LOOPBACK,
        port=port,
        access_log=False,
        log_level="warning",
        lifespan=lifespan,
        timeout_graceful_shutdown=1,
        ws="none",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not thread.is_alive():
                pytest.fail("Test uvicorn server exited prematurely.")
            try:
                with socket.create_connection((LOOPBACK, port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.02)
        else:
            pytest.fail("Test uvicorn server did not listen before timeout.")
        yield
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_build_ngrok_policy_defaults_and_custom_paths():
    policy = build_ngrok_policy()
    expected_paths = ", ".join(f"'{p}'" for p in sorted(ALLOWED_OAUTH_PATHS))
    assert policy == {
        "on_http_request": [
            {
                "expressions": [f"!(req.url.raw_path in [{expected_paths}])"],
                "actions": [
                    {
                        "type": "custom-response",
                        "config": {"status_code": 404, "body": "Not Found"},
                    }
                ],
            }
        ]
    }
    assert "/mcp" in ALLOWED_OAUTH_PATHS
    assert "/.well-known/oauth-authorization-server" in ALLOWED_OAUTH_PATHS
    assert "/.well-known/oauth-protected-resource" in ALLOWED_OAUTH_PATHS
    assert "/.well-known/oauth-protected-resource/mcp" in ALLOWED_OAUTH_PATHS
    assert "/.well-known/openid-configuration" in ALLOWED_OAUTH_PATHS
    assert "/authorize" in ALLOWED_OAUTH_PATHS
    assert "/oauth/consent" in ALLOWED_OAUTH_PATHS
    assert "/token" in ALLOWED_OAUTH_PATHS
    assert "/register" in ALLOWED_OAUTH_PATHS
    assert "/revoke" in ALLOWED_OAUTH_PATHS

    custom = build_ngrok_policy(["/token", "/mcp", "/token"])
    assert custom["on_http_request"][0]["expressions"] == [
        "!(req.url.raw_path in ['/mcp', '/token'])"
    ]


@pytest.mark.parametrize(
    "bad_paths",
    [
        [],
        [""],
        ["mcp"],
        ["/mcp/"],
        ["/mcp?a=1"],
        ["/mcp#frag"],
        ["/%6dcp"],
        ["/mcp/../secret"],
        ["/mcp/./x"],
        ["//mcp"],
        ["/bad path"],
        ["/bad'path"],
        ['/bad"path'],
    ],
)
def test_build_ngrok_policy_rejects_invalid_paths(bad_paths):
    with pytest.raises(ValueError):
        build_ngrok_policy(bad_paths)


def test_allowed_paths_middleware_filters_raw_bytes_and_queries():
    async def ok_app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"ok"})

    guarded = _AllowedPaths(ok_app, ALLOWED_OAUTH_PATHS)

    async def _send_scope(raw_path: bytes) -> int:
        statuses: list[int] = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        await guarded(
            {"type": "http", "raw_path": raw_path, "path": raw_path.decode("latin-1")},
            receive,
            send,
        )
        return statuses[0]

    import asyncio

    for allowed_raw in (
        b"/mcp",
        b"/authorize?client_id=x",
        b"/oauth/consent?txn=y",
        b"/.well-known/oauth-authorization-server",
        b"/.well-known/oauth-protected-resource",
        b"/.well-known/oauth-protected-resource/mcp",
        b"/.well-known/openid-configuration",
        b"/token",
        b"/register",
        b"/revoke",
    ):
        assert asyncio.run(_send_scope(allowed_raw)) == 200

    for blocked_raw in (
        b"/",
        b"/mcp/",
        b"/%6dcp",
        b"/mcp/secret",
        b"/admin",
        b"/authorize/../secret",
        b"//mcp",
    ):
        assert asyncio.run(_send_scope(blocked_raw)) == 404

    # Also verify over real TCP/uvicorn so encoded tricks cannot bypass HTTP parsing
    port = _free_port()
    with _run_uvicorn(guarded, port, lifespan="off"):
        conn = HTTPConnection(LOOPBACK, port, timeout=5)
        try:
            for path in ("/authorize?client_id=x", "/oauth/consent?txn=y", "/mcp"):
                conn.request("GET", path)
                resp = conn.getresponse()
                resp.read()
                assert resp.status == 200
            for bad in ("/", "/mcp/", "/%6dcp", "/mcp/secret", "/admin"):
                conn.request("GET", bad)
                resp = conn.getresponse()
                resp.read()
                assert resp.status == 404
        finally:
            conn.close()


def test_run_oauth_session_configures_uvicorn_and_guards():
    mcp = FastMCP(name="live-repo-mcp")
    with patch("live_repo_mcp.tunnel.uvicorn.run") as mock_run:
        run_oauth_session(mcp, port=8765, public_domain="demo.ngrok.app")

    mock_run.assert_called_once()
    app_arg = mock_run.call_args.args[0]
    assert isinstance(app_arg, _AllowedPaths)
    kwargs = mock_run.call_args.kwargs
    assert kwargs["host"] == LOOPBACK
    assert kwargs["port"] == 8765
    assert kwargs["access_log"] is False
    assert kwargs["ws"] == "none"


def test_oauth_mcp_ready_probe(tmp_path: Path):
    unused_port = _free_port()
    assert oauth_mcp_ready(unused_port, timeout=0.5) is False
    assert oauth_mcp_ready(unused_port, timeout=0) is False

    # Unprotected server lacks OAuth metadata and returns 200/400 instead of 401 -> False
    plain_port = _free_port()
    plain_app = FastMCP(name="live-repo-mcp").http_app(
        path=MCP_PATH, transport="streamable-http"
    )
    with _run_uvicorn(plain_app, plain_port):
        assert oauth_mcp_ready(plain_port, timeout=2.0) is False

    # OAuth-protected server behind _AllowedPaths -> True
    oauth_port = _free_port()
    provider = LiveRepoOAuthProvider(
        base_url=f"http://{LOOPBACK}:{oauth_port}",
        client_id="client-1",
        client_secret="secret-1",
        owner_passcode="passcode-1",
        state_file=tmp_path / "state.json",
    )
    oauth_http = FastMCP(name="live-repo-mcp", auth=provider).http_app(
        path=MCP_PATH,
        transport="streamable-http",
        host_origin_protection=True,
        allowed_hosts=[LOOPBACK],
        allowed_origins=[],
    )
    with _run_uvicorn(_AllowedPaths(oauth_http, ALLOWED_OAUTH_PATHS), oauth_port):
        assert oauth_mcp_ready(oauth_port, timeout=5.0) is True
        # Sanity check with httpx2 that /%6dcp returns 404 on raw socket
        conn = HTTPConnection(LOOPBACK, oauth_port, timeout=5)
        try:
            conn.request("GET", "/%6dcp")
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 404
        finally:
            conn.close()
        # Check unused httpx2 import is exercised cleanly
        with httpx2.Client(base_url=f"http://{LOOPBACK}:{oauth_port}", timeout=5.0) as client:
            meta = client.get("/.well-known/oauth-authorization-server")
            assert meta.status_code == 200
