"""LiveRepoMCP FastMCP Server Entrypoint and Application Wiring."""

import argparse
import asyncio
import json
import logging
import os
from collections.abc import Sequence
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.server.auth import AuthProvider

from live_repo_mcp.auth.oauth_provider import (
    DEFAULT_ALLOWED_REDIRECT_URIS,
    LiveRepoOAuthProvider,
)
from live_repo_mcp.core.registry import load_projects_config
from live_repo_mcp.core.write_guard import WriteGate
from live_repo_mcp.desktop_config import (
    normalize_domain,
    validate_project_root,
    validate_redirect_uri_pattern,
)
from live_repo_mcp.tools import register_analysis_tools, register_edit_tool
from live_repo_mcp.tunnel import run_oauth_session

ANALYSIS_WORKFLOW = (
    "Workflow:\n"
    "1. Tier 1 (Orientation): Call get_project_overview for files, entry docs, and ADRs.\n"
    "2. Tier 2 (Investigation): Use investigate_codebase to locate symbols, matches, and call/impact graphs.\n"
    "3. Tier 3 (Evidence): Call inspect_evidence to read exact lines, symbols, or git diffs.\n"
)
WRITE_WORKFLOW = (
    "4. Tier 4 (Write): Inspect targets first, batch changes into apply_edits "
    "(optional expected_worktree_fingerprint), and verify diff/tree_state.\n"
)
SERVER_INSTRUCTIONS = f"LiveRepoMCP read-only code analysis for registered repositories.\n{ANALYSIS_WORKFLOW}"
SERVER_WRITE_INSTRUCTIONS = f"LiveRepoMCP code analysis and guarded editing for registered repositories.\n{ANALYSIS_WORKFLOW}{WRITE_WORKFLOW}"
SESSION_INSTRUCTIONS = f"LiveRepoMCP read-only code analysis for one repository.\n{ANALYSIS_WORKFLOW}"
SESSION_WRITE_INSTRUCTIONS = f"LiveRepoMCP code analysis and guarded editing for one repository.\n{ANALYSIS_WORKFLOW}{WRITE_WORKFLOW}"


def create_app(
    *, allow_write: bool = False, write_gate: WriteGate | None = None
) -> FastMCP:
    """Create the local MCP app with analysis tools, health check, and optional write tool."""
    has_write = allow_write or write_gate is not None
    mcp = FastMCP(
        name="live-repo-mcp",
        instructions=SERVER_WRITE_INSTRUCTIONS if has_write else SERVER_INSTRUCTIONS,
    )

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        description="Check readiness status of the LiveRepoMCP server.",
    )
    def ping() -> dict[str, str]:
        return {"status": "ok", "system": "LiveRepoMCP"}

    register_analysis_tools(mcp)
    if has_write:
        gate = write_gate if write_gate is not None else WriteGate(default_enabled=True)
        register_edit_tool(mcp, write_gate=gate)

    return mcp


def create_session_app(
    config_path: Path,
    *,
    auth: AuthProvider | None = None,
    allow_write: bool = False,
    write_gate: WriteGate | None = None,
) -> FastMCP:
    """Create a repository-scoped MCP app (read-only by default, optional guarded write)."""
    projects = load_projects_config(config_path)
    if len(projects) != 1:
        raise ValueError("A desktop session registry must contain exactly one project.")

    project_id, project = next(iter(projects.items()))
    if project_id != project.project_id or not project_id.strip():
        raise ValueError("Desktop session project ID must match the registry key.")
    root = Path(project.root_path)
    if not root.is_absolute():
        raise ValueError("Desktop session project root must be absolute.")
    projects[project_id] = project.model_copy(
        update={"root_path": str(validate_project_root(root))}
    )

    has_write = allow_write or write_gate is not None
    base_instructions = SESSION_WRITE_INSTRUCTIONS if has_write else SESSION_INSTRUCTIONS
    session_instructions = (
        f"Active project_id: '{project_id}' (pass directly; skip project listing).\n"
        f"{base_instructions}"
    )
    mcp = FastMCP(
        name="live-repo-mcp",
        instructions=session_instructions,
        auth=auth,
    )
    register_analysis_tools(mcp, config_path=config_path, projects=projects)
    if has_write:
        gate = write_gate if write_gate is not None else WriteGate(default_enabled=True)
        register_edit_tool(
            mcp, config_path=config_path, projects=projects, write_gate=gate
        )
    return mcp


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for LiveRepoMCP server."""
    parser = argparse.ArgumentParser(
        prog="live-repo-server",
        description="LiveRepoMCP Server",
    )
    default_transport = os.environ.get("LIVE_REPO_MCP_TRANSPORT", "stdio").lower()
    default_host = os.environ.get("LIVE_REPO_MCP_HOST", "127.0.0.1")
    default_port_str = os.environ.get("LIVE_REPO_MCP_PORT", "8000")
    try:
        default_port = int(default_port_str)
    except ValueError:
        default_port = 8000
    default_path = os.environ.get("LIVE_REPO_MCP_PATH", "/mcp/v1")

    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse", "http"],
        default=default_transport,
        help="Transport protocol (default: stdio, env: LIVE_REPO_MCP_TRANSPORT)",
    )
    parser.add_argument(
        "--host",
        default=default_host,
        help="Bind host for HTTP transports (default: 127.0.0.1, env: LIVE_REPO_MCP_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help="Bind port for HTTP transports (default: 8000, env: LIVE_REPO_MCP_PORT)",
    )
    parser.add_argument(
        "--path",
        default=default_path,
        help="Endpoint path for HTTP transports (default: /mcp/v1, env: LIVE_REPO_MCP_PATH)",
    )
    parser.add_argument(
        "--session-config",
        type=Path,
        help="Run a loopback-only OAuth 2.1 session using this one-project registry",
    )
    parser.add_argument(
        "--allow-write",
        action="store_true",
        help="Enable guarded apply_edits tool (default: read-only)",
    )
    parser.add_argument(
        "--write-gate-file",
        type=Path,
        help="Optional live JSON gate file controlling hot-toggle write access",
    )
    return parser


def _parse_redirect_uris_env(raw: str | None) -> list[str]:
    if raw is None:
        return list(DEFAULT_ALLOWED_REDIRECT_URIS)
    data = json.loads(raw)
    if not isinstance(data, list) or not data or not all(isinstance(u, str) for u in data):
        raise ValueError(
            "LIVE_REPO_MCP_OAUTH_REDIRECT_URIS must be a non-empty JSON string list."
        )
    return [validate_redirect_uri_pattern(uri) for uri in data]


def _run_session(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    client_id = os.environ.pop("LIVE_REPO_MCP_OAUTH_CLIENT_ID", None)
    client_secret = os.environ.pop("LIVE_REPO_MCP_OAUTH_CLIENT_SECRET", None)
    owner_passcode = os.environ.pop("LIVE_REPO_MCP_OAUTH_OWNER_PASSCODE", None)
    domain = os.environ.pop("LIVE_REPO_MCP_SESSION_DOMAIN", None)
    raw_redirects = os.environ.pop("LIVE_REPO_MCP_OAUTH_REDIRECT_URIS", None)
    state_file_raw = os.environ.pop("LIVE_REPO_MCP_OAUTH_STATE_FILE", None)
    log_file_raw = os.environ.pop("LIVE_REPO_MCP_OAUTH_LOG_FILE", None)

    if log_file_raw:
        try:
            log_path = Path(log_file_raw)
            log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            oauth_logger = logging.getLogger("live_repo_mcp.oauth")
            oauth_logger.setLevel(logging.INFO)
            handler = logging.FileHandler(log_path, encoding="utf-8")
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(message)s")
            )
            oauth_logger.addHandler(handler)
        except OSError:
            pass

    if not client_id:
        parser.error("OAuth sessions require LIVE_REPO_MCP_OAUTH_CLIENT_ID.")
    if not client_secret or len(client_secret) < 32:
        parser.error("OAuth sessions require a valid LIVE_REPO_MCP_OAUTH_CLIENT_SECRET.")
    if not owner_passcode or len(owner_passcode) < 12:
        parser.error("OAuth sessions require a valid LIVE_REPO_MCP_OAUTH_OWNER_PASSCODE.")
    if not domain:
        parser.error("OAuth sessions require LIVE_REPO_MCP_SESSION_DOMAIN.")
    if not 1 <= args.port <= 65535:
        parser.error("OAuth sessions require a port between 1 and 65535.")

    try:
        public_domain = normalize_domain(domain)
    except ValueError:
        parser.error("LIVE_REPO_MCP_SESSION_DOMAIN is invalid.")

    try:
        allowed_redirect_uris = _parse_redirect_uris_env(raw_redirects)
    except (ValueError, json.JSONDecodeError):
        parser.error("LIVE_REPO_MCP_OAUTH_REDIRECT_URIS is invalid.")

    state_file = Path(state_file_raw) if state_file_raw else None
    provider = LiveRepoOAuthProvider(
        base_url=f"https://{public_domain}",
        client_id=client_id,
        client_secret=client_secret,
        owner_passcode=owner_passcode,
        allowed_redirect_uris=allowed_redirect_uris,
        state_file=state_file,
    )

    write_gate: WriteGate | None = None
    if args.write_gate_file is not None:
        write_gate = WriteGate(args.write_gate_file, default_enabled=args.allow_write)
    elif args.allow_write:
        write_gate = WriteGate(default_enabled=True)

    run_oauth_session(
        create_session_app(
            args.session_config,
            auth=provider,
            allow_write=args.allow_write,
            write_gate=write_gate,
        ),
        port=args.port,
        public_domain=public_domain,
    )


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint: read flags/environment and start FastMCP server."""
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.session_config is not None:
            _run_session(args, parser)
        else:
            if args.write_gate_file is not None:
                app = create_app(
                    allow_write=args.allow_write,
                    write_gate=WriteGate(
                        args.write_gate_file, default_enabled=args.allow_write
                    ),
                )
            elif args.allow_write:
                app = create_app(allow_write=True)
            else:
                app = create_app()

            if args.transport == "stdio":
                app.run(transport="stdio")
            else:
                app.run(
                    transport=args.transport,
                    host=args.host,
                    port=args.port,
                    path=args.path,
                )
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except BaseExceptionGroup as eg:
        _, rest = eg.split(
            lambda exc: isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError))
        )
        if rest is not None:
            raise rest


if __name__ == "__main__":
    main()
