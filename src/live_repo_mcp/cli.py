"""Lightweight unified CLI dispatcher for LiveRepoMCP."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Sequence

_HELP_TEXT = """\
usage: live-repo <command> [args...]

LiveRepoMCP - Connect your local Git repositories to web-based AI.

commands:
  doctor    Check local dependencies (git, ngrok, ripgrep, ast-grep, codegraph, tkinter)
  web       Run a scoped OAuth 2.1 web MCP session over ngrok
  desktop   Launch the LiveRepoMCP Desktop GUI (Tkinter)
  server    Run the LiveRepoMCP server directly (stdio or HTTP)

options:
  -h, --help  Show this help message and exit
"""


def _coerce_exit_code(code: object) -> int:
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    return 1


def _handle_system_exit(exc: SystemExit) -> int:
    if isinstance(exc.code, str):
        print(exc.code, file=sys.stderr)
        return 1
    return _coerce_exit_code(exc.code)


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch `live-repo <subcommand>` with lazy subcommand imports."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(_HELP_TEXT, end="")
        return 0

    command, rest = args[0], args[1:]

    if command == "doctor":
        doctor = importlib.import_module("live_repo_mcp.doctor")

        return _coerce_exit_code(doctor.main(rest))

    if command == "web":
        web_cli = importlib.import_module("live_repo_mcp.web_cli")

        try:
            return _coerce_exit_code(web_cli.main(rest))
        except SystemExit as exc:
            return _handle_system_exit(exc)

    if command == "desktop":
        if rest in (["-h"], ["--help"]):
            print(
                "usage: live-repo desktop\n\nLaunch the LiveRepoMCP Desktop GUI (Tkinter)."
            )
            return 0
        if rest:
            print(
                f"live-repo desktop: unrecognized arguments: {' '.join(rest)}",
                file=sys.stderr,
            )
            return 2
        try:
            desktop_ui = importlib.import_module("live_repo_mcp.desktop_ui")
        except ModuleNotFoundError as exc:
            if exc.name in {"tkinter", "_tkinter"}:
                print(
                    "tkinter is not available in this Python environment. "
                    "Run 'live-repo doctor' for installation hints or use 'live-repo web'.",
                    file=sys.stderr,
                )
                return 1
            raise
        desktop_ui.main()
        return 0

    if command == "server":
        app = importlib.import_module("live_repo_mcp.app")

        try:
            return _coerce_exit_code(app.main(rest))
        except SystemExit as exc:
            return _handle_system_exit(exc)

    print(
        f"Unknown command: {command!r}. Run 'live-repo --help' for available commands.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
