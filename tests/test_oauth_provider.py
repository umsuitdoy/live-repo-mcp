"""Tests for LiveRepoOAuthProvider (OAuth 2.1, DCR, consent gate, hashed persistence)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html as html_module
import logging
import re
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from mcp.server.auth.provider import (
    AuthorizationParams,
    AuthorizeError,
    RegistrationError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata
from pydantic import AnyUrl

from live_repo_mcp.auth import (
    DEFAULT_ALLOWED_REDIRECT_URIS,
    LiveRepoOAuthProvider,
    clear_oauth_state,
)
from live_repo_mcp.tunnel import ALLOWED_OAUTH_PATHS, LOOPBACK, MCP_PATH, _AllowedPaths

CLIENT_ID = "gemini-static-client"
CLIENT_SECRET = "super-secret-client-credential"
OWNER_PASSCODE = "owner-secret-passcode-123"
GOOGLE_REDIRECT = "https://oauth-redirect.googleusercontent.com/r/project-123"
VERTEX_REDIRECT = "https://vertexaisearch.cloud.google.com/oauth-redirect"


def _pkce_pair() -> tuple[str, str]:
    verifier = "verifier-" + ("a" * 48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _extract_hidden_inputs(body: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for match in re.finditer(
        r'<input[^>]+type="hidden"[^>]+name="([^"]+)"[^>]+value="([^"]*)"', body
    ):
        fields[match.group(1)] = html_module.unescape(match.group(2))
    return fields


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        return int(sock.getsockname()[1])


@contextmanager
def _running_oauth_server(
    provider: LiveRepoOAuthProvider, port: int
) -> Iterator[str]:
    mcp_app = FastMCP(name="live-repo-mcp", auth=provider)

    @mcp_app.tool(description="Ping test tool")
    def ping() -> dict[str, str]:
        return {"status": "ok"}

    http_app = mcp_app.http_app(
        path=MCP_PATH,
        transport="streamable-http",
        host_origin_protection=True,
        allowed_hosts=[LOOPBACK],
        allowed_origins=[],
    )
    config = uvicorn.Config(
        _AllowedPaths(http_app, ALLOWED_OAUTH_PATHS),
        host=LOOPBACK,
        port=port,
        access_log=False,
        log_level="warning",
        lifespan="on",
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
                pytest.fail("OAuth test server exited prematurely.")
            try:
                with socket.create_connection((LOOPBACK, port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.02)
        else:
            pytest.fail("OAuth test server did not listen before timeout.")
        yield f"http://{LOOPBACK}:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def _make_provider(
    base_url: str, *, state_file: Path | None = None, access_token_ttl: int = 3600
) -> LiveRepoOAuthProvider:
    return LiveRepoOAuthProvider(
        base_url=base_url,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        owner_passcode=OWNER_PASSCODE,
        state_file=state_file,
        access_token_ttl=access_token_ttl,
    )


async def _authorize_and_consent(
    client: httpx2.AsyncClient,
    *,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    state: str = "state-xyz",
    passcode: str = OWNER_PASSCODE,
) -> tuple[str, dict[str, str]]:
    auth_resp = await client.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
            "scope": "mcp",
        },
        follow_redirects=False,
    )
    assert auth_resp.status_code == 302
    assert auth_resp.headers["cache-control"] == "no-store"
    consent_location = auth_resp.headers["location"]
    parsed_consent = urlparse(consent_location)
    assert parsed_consent.path == "/oauth/consent"

    consent_get = await client.get(
        f"{parsed_consent.path}?{parsed_consent.query}",
        follow_redirects=False,
    )
    assert consent_get.status_code == 200
    assert consent_get.headers["cache-control"] == "no-store"
    assert consent_get.headers["x-frame-options"] == "DENY"
    assert (
        consent_get.headers["content-security-policy"]
        == "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
    )
    assert "form-action" not in consent_get.headers["content-security-policy"]
    hidden = _extract_hidden_inputs(consent_get.text)
    assert "txn" in hidden and "csrf_token" in hidden

    consent_post = await client.post(
        "/oauth/consent",
        data={
            "txn": hidden["txn"],
            "csrf_token": hidden["csrf_token"],
            "action": "approve",
            "passcode": f"  {passcode}  ",
        },
        follow_redirects=False,
    )
    assert consent_post.status_code == 303
    assert consent_post.headers["cache-control"] == "no-store"
    callback = urlparse(consent_post.headers["location"])
    qs = {k: v[0] for k, v in parse_qs(callback.query).items()}
    return consent_post.headers["location"], qs


def test_discovery_metadata_endpoints(tmp_path: Path):
    base_url = "https://live-repo.example.test"
    provider = _make_provider(base_url, state_file=tmp_path / "oauth.json")
    app = FastMCP(name="live-repo-mcp", auth=provider).http_app(
        path=MCP_PATH, transport="streamable-http"
    )

    async def _check() -> None:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url=base_url,
            timeout=5.0,
        ) as client:
            as_resp = await client.get("/.well-known/oauth-authorization-server")
            assert as_resp.status_code == 200
            as_meta = as_resp.json()
            assert as_meta["issuer"] == f"{base_url}/"
            assert as_meta["authorization_endpoint"] == f"{base_url}/authorize"
            assert as_meta["token_endpoint"] == f"{base_url}/token"
            assert as_meta["registration_endpoint"] == f"{base_url}/register"
            assert as_meta["revocation_endpoint"] == f"{base_url}/revoke"
            assert as_meta["scopes_supported"] == ["mcp"]
            assert as_meta["code_challenge_methods_supported"] == ["S256"]
            assert as_meta["authorization_response_iss_parameter_supported"] is True

            oidc_resp = await client.get("/.well-known/openid-configuration")
            assert oidc_resp.status_code == 200
            assert oidc_resp.json() == as_meta

            prm_mcp = await client.get("/.well-known/oauth-protected-resource/mcp")
            assert prm_mcp.status_code == 200
            prm_data = prm_mcp.json()
            assert prm_data["resource"] == f"{base_url}/mcp"
            assert prm_data["authorization_servers"] == [f"{base_url}/"]
            assert prm_data["scopes_supported"] == ["mcp"]

            prm_root = await client.get("/.well-known/oauth-protected-resource")
            assert prm_root.status_code == 200
            assert prm_root.json() == prm_data

    asyncio.run(_check())


def test_static_client_full_pkce_flow_and_mcp_access(tmp_path: Path):
    port = _free_port()
    base_url = f"http://{LOOPBACK}:{port}"
    provider = _make_provider(base_url, state_file=tmp_path / "oauth.json")
    verifier, challenge = _pkce_pair()

    with _running_oauth_server(provider, port):
        # Missing / invalid Bearer returns 401
        conn = HTTPConnection(LOOPBACK, port, timeout=5)
        try:
            conn.request(
                "POST",
                MCP_PATH,
                b"{}",
                {
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
            )
            unauth = conn.getresponse()
            unauth.read()
            assert unauth.status == 401
            assert "Bearer" in (unauth.getheader("WWW-Authenticate") or "")

            conn.request(
                "POST",
                MCP_PATH,
                b"{}",
                {
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                    "Authorization": "Bearer wrong-token",
                },
            )
            bad_auth = conn.getresponse()
            bad_auth.read()
            assert bad_auth.status == 401
        finally:
            conn.close()

        async def _run_static_flow() -> None:
            async with httpx2.AsyncClient(base_url=base_url, timeout=5.0) as client:
                location, qs = await _authorize_and_consent(
                    client,
                    client_id=CLIENT_ID,
                    redirect_uri=GOOGLE_REDIRECT,
                    code_challenge=challenge,
                    state="st-1",
                )
                assert location.startswith(f"{GOOGLE_REDIRECT}?")
                assert qs["state"] == "st-1"
                assert qs["iss"] == f"{base_url}/"
                code = qs["code"]

                # Exchange using client_secret_post
                token_resp = await client.post(
                    "/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": GOOGLE_REDIRECT,
                        "client_id": CLIENT_ID,
                        "client_secret": CLIENT_SECRET,
                        "code_verifier": verifier,
                    },
                )
                assert token_resp.status_code == 200
                tokens = token_resp.json()
                assert tokens["token_type"] == "Bearer"
                assert tokens["scope"] == "mcp"
                access_token = tokens["access_token"]
                refresh_token = tokens["refresh_token"]

                # Auth code is single-use
                replay_resp = await client.post(
                    "/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": GOOGLE_REDIRECT,
                        "client_id": CLIENT_ID,
                        "client_secret": CLIENT_SECRET,
                        "code_verifier": verifier,
                    },
                )
                assert replay_resp.status_code == 401

                transport = StreamableHttpTransport(
                    url=f"{base_url}{MCP_PATH}",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                async with asyncio.timeout(10), Client(transport) as mcp_client:
                    tools = await mcp_client.list_tools()
                assert [tool.name for tool in tools] == ["ping"]

                # Also verify static client works with HTTP Basic Auth (without client_id in body)
                basic_header = base64.b64encode(
                    f"{CLIENT_ID}:{CLIENT_SECRET}".encode()
                ).decode("ascii")
                refresh_resp = await client.post(
                    "/token",
                    headers={"Authorization": f"Basic {basic_header}"},
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": refresh_token,
                    },
                )
                assert refresh_resp.status_code == 200
                rotated = refresh_resp.json()
                assert rotated["access_token"] != access_token
                assert rotated["refresh_token"] != refresh_token

        asyncio.run(_run_static_flow())


def test_consent_gate_errors_deny_and_attempt_cap():
    base_url = "https://live-repo.example.test"
    provider = _make_provider(base_url)
    app = FastMCP(name="live-repo-mcp", auth=provider).http_app(
        path=MCP_PATH, transport="streamable-http"
    )
    _, challenge = _pkce_pair()

    async def _check() -> None:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url=base_url,
            timeout=5.0,
        ) as client:
            # Missing/unknown txn -> 400
            missing = await client.get("/oauth/consent?txn=missing")
            assert missing.status_code == 400

            # Start flow 1 -> deny
            auth1 = await client.get(
                "/authorize",
                params={
                    "client_id": CLIENT_ID,
                    "redirect_uri": VERTEX_REDIRECT,
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "deny-state",
                },
                follow_redirects=False,
            )
            consent_url = urlparse(auth1.headers["location"])
            page1 = await client.get(f"{consent_url.path}?{consent_url.query}")
            hidden1 = _extract_hidden_inputs(page1.text)

            # Wrong CSRF -> 403 and does not destroy transaction
            bad_csrf = await client.post(
                "/oauth/consent",
                data={
                    "txn": hidden1["txn"],
                    "csrf_token": "wrong-csrf",
                    "action": "approve",
                    "passcode": OWNER_PASSCODE,
                },
                follow_redirects=False,
            )
            assert bad_csrf.status_code == 403

            deny_resp = await client.post(
                "/oauth/consent",
                data={
                    "txn": hidden1["txn"],
                    "csrf_token": hidden1["csrf_token"],
                    "action": "deny",
                },
                follow_redirects=False,
            )
            assert deny_resp.status_code == 303
            deny_loc = urlparse(deny_resp.headers["location"])
            deny_qs = {k: v[0] for k, v in parse_qs(deny_loc.query).items()}
            assert deny_qs == {
                "error": "access_denied",
                "state": "deny-state",
                "iss": f"{base_url}/",
            }

            # Start flow 2 -> wrong passcode 5 times invalidates txn
            auth2 = await client.get(
                "/authorize",
                params={
                    "client_id": CLIENT_ID,
                    "redirect_uri": VERTEX_REDIRECT,
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "cap-state",
                },
                follow_redirects=False,
            )
            consent_url2 = urlparse(auth2.headers["location"])
            page2 = await client.get(f"{consent_url2.path}?{consent_url2.query}")
            hidden2 = _extract_hidden_inputs(page2.text)

            for _ in range(5):
                wrong = await client.post(
                    "/oauth/consent",
                    data={
                        "txn": hidden2["txn"],
                        "csrf_token": hidden2["csrf_token"],
                        "action": "approve",
                        "passcode": "wrong-passcode",
                    },
                    follow_redirects=False,
                )
                assert wrong.status_code == 403

            after_lockout = await client.get(
                f"{consent_url2.path}?{consent_url2.query}"
            )
            assert after_lockout.status_code == 400

    asyncio.run(_check())


def test_refresh_rotation_hashed_persistence_and_clear_state(tmp_path: Path):
    base_url = "https://live-repo.example.test"
    state_file = tmp_path / "oauth_state.json"
    provider1 = _make_provider(base_url, state_file=state_file)
    app1 = FastMCP(name="live-repo-mcp", auth=provider1).http_app(
        path=MCP_PATH, transport="streamable-http"
    )
    verifier, challenge = _pkce_pair()

    async def _run() -> None:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app1),
            base_url=base_url,
            timeout=5.0,
        ) as client:
            # Register a DCR client as well so DCR persistence across restart is verified
            reg = await client.post(
                "/register",
                json={
                    "client_name": "Test DCR",
                    "redirect_uris": [GOOGLE_REDIRECT],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "client_secret_post",
                },
            )
            assert reg.status_code == 201
            dcr = reg.json()

            _, qs = await _authorize_and_consent(
                client,
                client_id=dcr["client_id"],
                redirect_uri=GOOGLE_REDIRECT,
                code_challenge=challenge,
                state="persist-1",
            )
            tok_resp = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": qs["code"],
                    "redirect_uri": GOOGLE_REDIRECT,
                    "client_id": dcr["client_id"],
                    "client_secret": dcr["client_secret"],
                    "code_verifier": verifier,
                },
            )
            assert tok_resp.status_code == 200
            pair1 = tok_resp.json()

            # Verify state_file does NOT store plaintext tokens or secrets
            raw_state = state_file.read_text(encoding="utf-8")
            assert pair1["access_token"] not in raw_state
            assert pair1["refresh_token"] not in raw_state
            assert dcr["client_secret"] not in raw_state
            assert OWNER_PASSCODE not in raw_state
            assert CLIENT_SECRET not in raw_state

            # Refresh rotates and revokes old pair
            rot_resp = await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": pair1["refresh_token"],
                    "client_id": dcr["client_id"],
                    "client_secret": dcr["client_secret"],
                },
            )
            assert rot_resp.status_code == 200
            pair2 = rot_resp.json()
            assert pair2["access_token"] != pair1["access_token"]
            assert pair2["refresh_token"] != pair1["refresh_token"]

            # Old refresh token is rejected
            reuse = await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": pair1["refresh_token"],
                    "client_id": dcr["client_id"],
                    "client_secret": dcr["client_secret"],
                },
            )
            assert reuse.status_code == 401

        # Simulate restart: create a new provider pointing at the same state_file
        provider2 = _make_provider(base_url, state_file=state_file)
        app2 = FastMCP(name="live-repo-mcp", auth=provider2).http_app(
            path=MCP_PATH, transport="streamable-http"
        )

        assert await provider2.load_access_token(pair1["access_token"]) is None
        loaded = await provider2.load_access_token(pair2["access_token"])
        assert loaded is not None
        assert loaded.client_id == dcr["client_id"]
        assert loaded.scopes == ["mcp"]

        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app2),
            base_url=base_url,
            timeout=5.0,
        ) as client2:
            rot2 = await client2.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": pair2["refresh_token"],
                    "client_id": dcr["client_id"],
                    "client_secret": dcr["client_secret"],
                },
            )
            assert rot2.status_code == 200
            pair3 = rot2.json()

            # Revocation endpoint revokes pair3
            rev = await client2.post(
                "/revoke",
                data={
                    "token": pair3["refresh_token"],
                    "token_type_hint": "refresh_token",
                    "client_id": dcr["client_id"],
                    "client_secret": dcr["client_secret"],
                },
            )
            assert rev.status_code == 200

        assert await provider2.load_access_token(pair3["access_token"]) is None

        clear_oauth_state(state_file)
        assert not state_file.exists()
        provider3 = _make_provider(base_url, state_file=state_file)
        assert await provider3.load_access_token(pair2["access_token"]) is None
        assert await provider3.get_client(dcr["client_id"]) is None

    asyncio.run(_run())


def test_dcr_and_authorize_redirect_uri_whitelist_and_logging(caplog):
    base_url = "https://live-repo.example.test"
    provider = _make_provider(base_url)
    app = FastMCP(name="live-repo-mcp", auth=provider).http_app(
        path=MCP_PATH, transport="streamable-http"
    )
    verifier, challenge = _pkce_pair()

    assert "https://vertexaisearch.cloud.google.com/oauth-redirect" in DEFAULT_ALLOWED_REDIRECT_URIS

    async def _run() -> None:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url=base_url,
            timeout=5.0,
        ) as client:
            dcr_client_id = None
            for good_uri in (GOOGLE_REDIRECT, VERTEX_REDIRECT):
                ok = await client.post(
                    "/register",
                    json={
                        "client_name": "Gemini",
                        "redirect_uris": [good_uri],
                        "grant_types": ["authorization_code", "refresh_token"],
                        "response_types": ["code"],
                        "token_endpoint_auth_method": "none",
                    },
                )
                assert ok.status_code == 201
                dcr_client_id = ok.json()["client_id"]

            # Public DCR client completes PKCE authorization & token exchange
            assert dcr_client_id is not None
            _, qs = await _authorize_and_consent(
                client,
                client_id=dcr_client_id,
                redirect_uri=VERTEX_REDIRECT,
                code_challenge=challenge,
                state="dcr-public",
            )
            tok = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": qs["code"],
                    "redirect_uri": VERTEX_REDIRECT,
                    "client_id": dcr_client_id,
                    "code_verifier": verifier,
                },
            )
            assert tok.status_code == 200

            for bad_uri in (
                "https://evil.example/cb",
                "javascript:alert(1)",
            ):
                bad = await client.post(
                    "/register",
                    json={
                        "client_name": "Evil",
                        "redirect_uris": [bad_uri],
                        "grant_types": ["authorization_code"],
                        "response_types": ["code"],
                        "token_endpoint_auth_method": "none",
                    },
                )
                assert bad.status_code == 400
                assert bad.json()["error"] == "invalid_redirect_uri"

            # Reject non-whitelisted redirect_uri at /authorize
            bad_auth = await client.get(
                "/authorize",
                params={
                    "client_id": CLIENT_ID,
                    "redirect_uri": "https://evil.example/cb",
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                },
                follow_redirects=False,
            )
            assert bad_auth.status_code == 400
            assert bad_auth.json()["error"] == "invalid_request"

        # Also test direct provider.authorize rejection
        static_client = await provider.get_client(CLIENT_ID)
        assert isinstance(static_client, OAuthClientInformationFull)
        with pytest.raises(AuthorizeError):
            await provider.authorize(
                static_client,
                AuthorizationParams(
                    state="s",
                    scopes=["mcp"],
                    code_challenge=challenge,
                    redirect_uri=AnyUrl("https://evil.example/cb"),
                    redirect_uri_provided_explicitly=True,
                ),
            )

        # Direct call to register_client with empty redirect_uris rejects cleanly
        with pytest.raises(RegistrationError):
            await provider.register_client(
                OAuthClientInformationFull.model_validate(
                    {
                        **OAuthClientMetadata(redirect_uris=None).model_dump(),
                        "client_id": "bad-empty-dcr",
                    }
                )
            )

    with caplog.at_level(logging.INFO, logger="live_repo_mcp.oauth"):
        asyncio.run(_run())

    logs = caplog.text
    assert 'event="register_client"' in logs
    assert 'event="authorize"' in logs
    assert "allowed=False" in logs
    assert "https://evil.example/cb" in logs
    assert CLIENT_SECRET not in logs
    assert OWNER_PASSCODE not in logs


def test_token_expiry_and_resource_validation(tmp_path: Path, monkeypatch):
    now = [1_700_000_000.0]
    monkeypatch.setattr("live_repo_mcp.auth.oauth_provider.time.time", lambda: now[0])

    base_url = "https://live-repo.example.test"
    provider = LiveRepoOAuthProvider(
        base_url=base_url,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        owner_passcode=OWNER_PASSCODE,
        state_file=tmp_path / "oauth_state.json",
        access_token_ttl=60,
        auth_code_ttl=30,
    )
    app = FastMCP(name="live-repo-mcp", auth=provider).http_app(
        path=MCP_PATH, transport="streamable-http"
    )
    verifier, challenge = _pkce_pair()

    async def _run() -> None:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url=base_url,
            timeout=5.0,
        ) as client:
            # Mismatched resource is rejected
            bad_res = await client.get(
                "/authorize",
                params={
                    "client_id": CLIENT_ID,
                    "redirect_uri": GOOGLE_REDIRECT,
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": "https://evil.example/mcp",
                    "state": "s1",
                },
                follow_redirects=False,
            )
            assert bad_res.status_code == 302
            assert "error=invalid_target" in bad_res.headers["location"]

            # Expired consent transaction fails with 400
            exp_auth = await client.get(
                "/authorize",
                params={
                    "client_id": CLIENT_ID,
                    "redirect_uri": GOOGLE_REDIRECT,
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": f"{base_url}/mcp",
                    "state": "s2",
                },
                follow_redirects=False,
            )
            consent_path = urlparse(exp_auth.headers["location"])
            now[0] += 301
            exp_page = await client.get(f"{consent_path.path}?{consent_path.query}")
            assert exp_page.status_code == 400

            # Valid resource -> code expires after auth_code_ttl
            _, qs_exp_code = await _authorize_and_consent(
                client,
                client_id=CLIENT_ID,
                redirect_uri=GOOGLE_REDIRECT,
                code_challenge=challenge,
                state="s3",
            )
            now[0] += 31
            exp_tok = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": qs_exp_code["code"],
                    "redirect_uri": GOOGLE_REDIRECT,
                    "client_id": CLIENT_ID,
                    "client_secret": CLIENT_SECRET,
                    "code_verifier": verifier,
                },
            )
            assert exp_tok.status_code == 401

            # Fresh flow -> access token expires after access_token_ttl, refresh still works
            auth_ok = await client.get(
                "/authorize",
                params={
                    "client_id": CLIENT_ID,
                    "redirect_uri": GOOGLE_REDIRECT,
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "resource": f"{base_url}/mcp",
                    "state": "s4",
                },
                follow_redirects=False,
            )
            c_url = urlparse(auth_ok.headers["location"])
            c_page = await client.get(f"{c_url.path}?{c_url.query}")
            hidden = _extract_hidden_inputs(c_page.text)
            c_post = await client.post(
                "/oauth/consent",
                data={
                    "txn": hidden["txn"],
                    "csrf_token": hidden["csrf_token"],
                    "action": "approve",
                    "passcode": OWNER_PASSCODE,
                },
                follow_redirects=False,
            )
            code = parse_qs(urlparse(c_post.headers["location"]).query)["code"][0]

            tok_resp = await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": GOOGLE_REDIRECT,
                    "client_id": CLIENT_ID,
                    "client_secret": CLIENT_SECRET,
                    "code_verifier": verifier,
                },
            )
            assert tok_resp.status_code == 200
            pair = tok_resp.json()
            loaded = await provider.load_access_token(pair["access_token"])
            assert loaded is not None
            assert loaded.resource == f"{base_url}/mcp"

            now[0] += 61
            assert await provider.load_access_token(pair["access_token"]) is None

            refreshed = await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": pair["refresh_token"],
                    "client_id": CLIENT_ID,
                    "client_secret": CLIENT_SECRET,
                },
            )
            assert refreshed.status_code == 200
            new_access = refreshed.json()["access_token"]
            new_loaded = await provider.load_access_token(new_access)
            assert new_loaded is not None
            assert new_loaded.resource == f"{base_url}/mcp"

    asyncio.run(_run())
