"""End-to-end integration tests for the OAuth 2.1 MCP session and live write gate."""

import asyncio
import base64
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError

from live_repo_mcp.app import main
from live_repo_mcp.core.write_guard import WriteGate
from live_repo_mcp.desktop_config import (
    generate_client_id,
    generate_client_secret,
    generate_owner_passcode,
)
from live_repo_mcp.tunnel import LOOPBACK

PUBLIC_DOMAIN = "example.test"
REDIRECT_URI = "https://vertexaisearch.cloud.google.com/oauth-redirect"


@pytest.mark.parametrize(
    "missing_var",
    [
        "LIVE_REPO_MCP_OAUTH_CLIENT_ID",
        "LIVE_REPO_MCP_OAUTH_CLIENT_SECRET",
        "LIVE_REPO_MCP_OAUTH_OWNER_PASSCODE",
        "LIVE_REPO_MCP_SESSION_DOMAIN",
    ],
)
def test_session_rejects_missing_oauth_env_without_disclosing_secrets(
    missing_var, monkeypatch, capsys
):
    secret = generate_client_secret()
    passcode = generate_owner_passcode()
    env = {
        "LIVE_REPO_MCP_OAUTH_CLIENT_ID": generate_client_id(),
        "LIVE_REPO_MCP_OAUTH_CLIENT_SECRET": secret,
        "LIVE_REPO_MCP_OAUTH_OWNER_PASSCODE": passcode,
        "LIVE_REPO_MCP_SESSION_DOMAIN": PUBLIC_DOMAIN,
    }
    for k, v in env.items():
        if k == missing_var:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)

    with pytest.raises(SystemExit) as exc:
        main(["--session-config", "registry.json"])

    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert missing_var in error
    assert secret not in error
    assert passcode not in error
    for k in env:
        assert k not in os.environ


def _wait_for_listener(server: subprocess.Popen, port: int) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and server.poll() is None:
        try:
            with socket.create_connection((LOOPBACK, port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    pytest.fail("OAuth session did not listen on loopback before the timeout.")


def _complete_oauth_flow(
    port: int, *, client_id: str, client_secret: str, owner_passcode: str
) -> str:
    verifier = "v" * 48
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    host_headers = {
        "Host": PUBLIC_DOMAIN,
        "Origin": f"https://{PUBLIC_DOMAIN}",
    }

    conn = HTTPConnection(LOOPBACK, port, timeout=5)
    try:
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT_URI,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st-123",
                "scope": "mcp",
            }
        )
        conn.request("GET", f"/authorize?{query}", headers=host_headers)
        res = conn.getresponse()
        res.read()
        assert res.status == 302
        consent_loc = res.getheader("Location")
        assert consent_loc is not None and "/oauth/consent?txn=" in consent_loc
        parsed_consent = urlparse(consent_loc)

        conn.request(
            "GET",
            f"{parsed_consent.path}?{parsed_consent.query}",
            headers=host_headers,
        )
        res2 = conn.getresponse()
        html_body = res2.read().decode("utf-8")
        assert res2.status == 200
        txn_match = re.search(r'name="txn"\s+value="([^"]+)"', html_body)
        csrf_match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_body)
        assert txn_match and csrf_match

        form = urlencode(
            {
                "txn": txn_match.group(1),
                "csrf_token": csrf_match.group(1),
                "passcode": owner_passcode,
                "action": "approve",
            }
        )
        conn.request(
            "POST",
            "/oauth/consent",
            body=form,
            headers={
                **host_headers,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        res3 = conn.getresponse()
        res3.read()
        assert res3.status == 303
        cb_loc = res3.getheader("Location")
        assert cb_loc is not None and cb_loc.startswith(REDIRECT_URI)
        cb_params = parse_qs(urlparse(cb_loc).query)
        code = cb_params["code"][0]
        assert cb_params["state"][0] == "st-123"

        token_body = urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": verifier,
            }
        )
        conn.request(
            "POST",
            "/token",
            body=token_body,
            headers={
                **host_headers,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        res4 = conn.getresponse()
        token_payload = json.loads(res4.read().decode("utf-8"))
        assert res4.status == 200
        return token_payload["access_token"]
    finally:
        conn.close()


def test_oauth_session_e2e_bearer_and_live_write_gate_and_no_secret_logs(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True, timeout=5)
    (repo / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")

    config = tmp_path / "registry.json"
    config.write_text(
        json.dumps({"projects": {"sample": {"root_path": str(repo)}}}),
        encoding="utf-8",
    )
    gate_file = tmp_path / "write-gate.json"
    gate = WriteGate(gate_file, default_enabled=False)
    gate.set_enabled(False)

    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        port = sock.getsockname()[1]

    client_id = generate_client_id()
    client_secret = generate_client_secret()
    owner_passcode = generate_owner_passcode()
    output = tmp_path / "server.log"
    env = {
        **os.environ,
        "LIVE_REPO_MCP_OAUTH_CLIENT_ID": client_id,
        "LIVE_REPO_MCP_OAUTH_CLIENT_SECRET": client_secret,
        "LIVE_REPO_MCP_OAUTH_OWNER_PASSCODE": owner_passcode,
        "LIVE_REPO_MCP_SESSION_DOMAIN": PUBLIC_DOMAIN,
        "LIVE_REPO_MCP_OAUTH_STATE_FILE": str(tmp_path / "oauth-state.json"),
        "FASTMCP_LOG_LEVEL": "INFO",
    }
    command = [
        sys.executable,
        "-m",
        "live_repo_mcp.app",
        "--session-config",
        str(config),
        "--port",
        str(port),
        "--write-gate-file",
        str(gate_file),
    ]
    with (
        output.open("wb") as log,
        subprocess.Popen(
            command, env=env, stdout=log, stderr=subprocess.STDOUT
        ) as server,
    ):
        try:
            _wait_for_listener(server, port)

            # Unlisted paths return 404; /mcp without Bearer returns 401
            conn = HTTPConnection(LOOPBACK, port, timeout=3)
            try:
                for wrong_path in ("/", "/mcp/v1", "/mcp/", "/%6dcp", "/legacy"):
                    conn.request("POST", wrong_path, headers={"Host": PUBLIC_DOMAIN})
                    resp = conn.getresponse()
                    resp.read()
                    assert resp.status == 404
                conn.request("POST", "/mcp", headers={"Host": PUBLIC_DOMAIN})
                unauth = conn.getresponse()
                unauth.read()
                assert unauth.status == 401
            finally:
                conn.close()

            access_token = _complete_oauth_flow(
                port,
                client_id=client_id,
                client_secret=client_secret,
                owner_passcode=owner_passcode,
            )

            async def verify_mcp():
                transport = StreamableHttpTransport(
                    url=f"http://{LOOPBACK}:{port}/mcp",
                    headers={
                        "Host": PUBLIC_DOMAIN,
                        "Origin": f"https://{PUBLIC_DOMAIN}",
                        "Authorization": f"Bearer {access_token}",
                    },
                )
                async with asyncio.timeout(10), Client(transport) as client:
                    tools = await client.list_tools()
                    assert {tool.name for tool in tools} == {
                        "get_project_overview",
                        "investigate_codebase",
                        "inspect_evidence",
                        "apply_edits",
                    }
                    # Locked while gate is OFF
                    with pytest.raises(ToolError, match="OFF"):
                        await client.call_tool(
                            "apply_edits",
                            {
                                "project_id": "sample",
                                "edits": [
                                    {
                                        "kind": "replace",
                                        "path": "demo.py",
                                        "old_text": "VALUE = 1",
                                        "new_text": "VALUE = 2",
                                    }
                                ],
                            },
                        )

                    # Hot toggle ON without restarting server
                    gate.set_enabled(True)
                    result = await client.call_tool(
                        "apply_edits",
                        {
                            "project_id": "sample",
                            "edits": [
                                {
                                    "kind": "replace",
                                    "path": "demo.py",
                                    "old_text": "VALUE = 1",
                                    "new_text": "VALUE = 2",
                                }
                            ],
                        },
                    )
                    assert result.data["applied"][0]["action"] == "modified"
                    assert (repo / "demo.py").read_text(encoding="utf-8") == "VALUE = 2\n"

            asyncio.run(verify_mcp())
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)

    logs = output.read_text(encoding="utf-8", errors="replace")
    assert client_secret not in logs
    assert owner_passcode not in logs
