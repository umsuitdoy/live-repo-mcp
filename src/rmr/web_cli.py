"""Run a scoped OAuth 2.1 web MCP session from a terminal without Tkinter."""

import argparse
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from time import sleep
from types import FrameType

from pydantic import ValidationError

from rmr.auth.oauth_provider import DEFAULT_ALLOWED_REDIRECT_URIS
from rmr.desktop_config import (
    DesktopSettings,
    build_public_url,
    generate_client_id,
    generate_client_secret,
    generate_owner_passcode,
    load_settings,
    save_settings,
)
from rmr.desktop_runtime import SessionController, desktop_data_dir


def _run_session(
    settings: DesktopSettings,
    settings_path: Path,
    *,
    rotate_auth: bool = False,
) -> str | None:
    controller = SessionController(data_dir=settings_path.parent)
    oauth_state_path = controller.oauth_state_path
    oauth_state_backup: bytes | None = None
    if rotate_auth and oauth_state_path.is_file():
        try:
            oauth_state_backup = oauth_state_path.read_bytes()
            controller.clear_auth_state()
        except OSError:
            return "Could not rotate persisted OAuth state."

    stop_requested = False

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal stop_requested
        stop_requested = True

    handlers = {
        sig: signal.signal(sig, request_stop) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    error = None
    announced = False
    try:
        print("Starting RMR (OAuth 2.1) and ngrok. Press Ctrl+C to stop.", file=sys.stderr)
        controller.start(settings, wait=False, hot_toggle=False)
        while not stop_requested:
            status = controller.status()
            if status.error:
                error = status.error
                break
            if status.tunnel == "online" and not announced:
                try:
                    save_settings(settings_path, settings)
                except OSError:
                    error = "Could not save the terminal session settings."
                    break
                if not stop_requested:
                    print(build_public_url(settings), flush=True)
                    mode_label = (
                        "ENABLED (apply_edits)" if settings.allow_write else "READ-ONLY"
                    )
                    print(
                        f"OAuth Client ID: {settings.oauth_client_id}\n"
                        f"OAuth Client Secret: {settings.oauth_client_secret.get_secret_value()}\n"
                        f"Owner Passcode (/oauth/consent): {settings.owner_passcode.get_secret_value()}\n"
                        f"Write mode: {mode_label}",
                        file=sys.stderr,
                        flush=True,
                    )
                    announced = True
            sleep(0.1)
    finally:
        try:
            controller.stop()
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)

    final_error = controller.status().error or error
    if rotate_auth and not announced and oauth_state_backup is not None:
        try:
            oauth_state_path.write_bytes(oauth_state_backup)
        except OSError:
            pass
    return final_error


def main(argv: Sequence[str] | None = None) -> int:
    """Validate CLI settings and run the OAuth 2.1 session in the foreground."""
    parser = argparse.ArgumentParser(
        prog="rmr-web",
        description="Share one Git worktree with a web MCP client via OAuth 2.1 and ngrok.",
    )
    parser.add_argument("--repo", required=True, type=Path, help="Root of a Git worktree")
    parser.add_argument("--domain", required=True, help="Your assigned ngrok domain")
    parser.add_argument("--port", type=int, default=8000, help="Local port (default: 8000)")
    write_group = parser.add_mutually_exclusive_group()
    write_group.add_argument(
        "--allow-write",
        action="store_true",
        help="Enable guarded apply_edits tool and remember ON for future runs",
    )
    write_group.add_argument(
        "--read-only",
        action="store_true",
        help="Force read-only mode and remember OFF for future runs",
    )
    parser.add_argument(
        "--rotate-auth",
        action="store_true",
        help="Rotate OAuth client secret and owner passcode and revoke existing tokens",
    )
    parser.add_argument(
        "--redirect-uri",
        action="append",
        dest="redirect_uris",
        help="Additional allowed OAuth redirect URI pattern (repeatable)",
    )
    args = parser.parse_args(argv)

    settings_path = desktop_data_dir() / "terminal-settings.json"
    previous = load_settings(settings_path)

    redirect_uris = list(DEFAULT_ALLOWED_REDIRECT_URIS)
    if args.redirect_uris:
        redirect_uris.extend(args.redirect_uris)

    try:
        candidate = DesktopSettings(
            project_root=args.repo,
            domain=args.domain,
            port=args.port,
            oauth_client_id=generate_client_id(),
            oauth_client_secret=generate_client_secret(),
            owner_passcode=generate_owner_passcode(),
            allowed_redirect_uris=redirect_uris,
            allow_write=bool(args.allow_write),
        )
    except ValidationError as exc:
        issues = exc.errors(include_input=False, include_context=False, include_url=False)
        parser.error("\n".join(f"{issue['loc'][0]}: {issue['msg']}" for issue in issues))
    except OSError:
        parser.error("Could not read the selected repository.")

    same_target = (
        previous is not None
        and previous.project_root == candidate.project_root
        and previous.domain == candidate.domain
    )
    if same_target and previous is not None:
        updates: dict[str, object] = {}
        if not args.rotate_auth:
            updates["oauth_client_id"] = previous.oauth_client_id
            updates["oauth_client_secret"] = previous.oauth_client_secret
            updates["owner_passcode"] = previous.owner_passcode
        if not args.redirect_uris:
            updates["allowed_redirect_uris"] = list(previous.allowed_redirect_uris)
        if args.allow_write:
            updates["allow_write"] = True
        elif args.read_only:
            updates["allow_write"] = False
        else:
            updates["allow_write"] = previous.allow_write
        candidate = candidate.model_copy(update=updates)

    error = _run_session(candidate, settings_path, rotate_auth=args.rotate_auth)
    if error:
        print(error, file=sys.stderr)
        return 1
    return 0
