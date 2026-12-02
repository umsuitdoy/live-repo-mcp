"""Run a scoped OAuth 2.1 web MCP session from a terminal without Tkinter."""

import argparse
import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from time import sleep
from types import FrameType
from typing import TextIO

from pydantic import SecretStr, ValidationError

from live_repo_mcp._clipboard import copy_to_clipboard
from live_repo_mcp.auth.oauth_provider import DEFAULT_ALLOWED_REDIRECT_URIS
from live_repo_mcp.desktop_config import (
    DesktopSettings,
    build_public_url,
    generate_client_id,
    generate_client_secret,
    generate_owner_passcode,
    load_settings,
    normalize_domain,
    save_settings,
    validate_project_root,
    validate_redirect_uri_pattern,
)
from live_repo_mcp.desktop_runtime import SessionController, desktop_data_dir

_POLL_SECONDS = 0.1
_GIT_DETECT_TIMEOUT_SECONDS = 5
_PROMPT = "live-repo> "
_NGROK_DOMAIN_HINT = (
    "Tip: Find or claim a static domain at https://dashboard.ngrok.com/domains"
)
_PASS_ERROR_VOCAB = (
    "Owner passcode must be at least 12 characters long. "
    "Owner passcode must use URL-safe characters [A-Za-z0-9_-]."
)
_COPY_ALIASES = {
    "/curl": "url",
    "/cid": "id",
    "/csec": "secret",
    "/cpass": "pass",
}
_DIRECT_COMMANDS = {
    "/help",
    "/status",
    "/write",
    "/show",
    "/copy",
    "/pass",
    "/rotate",
    "/repo",
    "/stop",
    "/quit",
}
_HELP_TEXT = """Available commands:
  /help                        Show this command list and aliases
  /status                      Show repo, MCP URL, tunnel state, write mode, and OAuth info
  /write [on|off]              Live-toggle apply_edits (or set on/off) without restarting
  /show                        Toggle showing or hiding OAuth credentials
  /copy <url|id|secret|pass>   Copy MCP URL, Client ID, Client Secret, or Owner Passcode
  /curl, /cid, /csec, /cpass   Short aliases for /copy url|id|secret|pass
  /pass [value]                Set or regenerate Owner Passcode (restarts session)
  /rotate                      Rotate OAuth credentials & revoke tokens (restarts session)
  /repo <path>                 Switch Git repository root (restarts session)
  /stop, /quit                 Stop the session and exit"""


@dataclass(frozen=True)
class SlashCommand:
    """Parsed interactive slash command."""

    name: str
    arg: str = ""


@dataclass
class _SessionState:
    controller: SessionController
    settings: DesktopSettings
    settings_path: Path
    show_secrets: bool = False
    stop_requested: bool = False
    session_active: bool = False


def _is_interactive() -> bool:
    return sys.stdin is not None and bool(
        getattr(sys.stdin, "isatty", None) and sys.stdin.isatty()
    )


def _parse_path_arg(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        cleaned = cleaned[1:-1].strip()
    return cleaned


def parse_slash_command(raw: str) -> SlashCommand | None:
    """Parse one line of interactive terminal input into a SlashCommand."""
    stripped = raw.strip()
    if not stripped:
        return None
    if not stripped.startswith("/"):
        return SlashCommand(name="unknown")
    parts = stripped.split(None, 1)
    token = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if token in _COPY_ALIASES:
        target = _COPY_ALIASES[token]
        combined = f"{target} {arg}" if arg else target
        return SlashCommand(name="copy", arg=combined)
    if token in _DIRECT_COMMANDS:
        return SlashCommand(name=token[1:], arg=arg)
    return SlashCommand(name="unknown")


def _redact_secrets(
    message: str,
    settings: DesktopSettings | None = None,
    *extra_secrets: str,
) -> str:
    redacted = message
    candidates: list[str] = []
    if settings is not None:
        candidates.append(settings.oauth_client_secret.get_secret_value())
        candidates.append(settings.owner_passcode.get_secret_value())
    for item in extra_secrets:
        if item:
            candidates.append(item)
    for secret in sorted(set(candidates), key=len, reverse=True):
        redacted = redacted.replace(secret, "[secret redacted]")
    return redacted


def _detect_git_root() -> Path | None:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            encoding="utf-8",
            shell=False,
            creationflags=(
                getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            ),
            timeout=_GIT_DETECT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    if res.returncode != 0:
        return None
    raw = res.stdout.rstrip("\r\n")
    if not raw:
        return None
    try:
        return validate_project_root(raw)
    except (ValueError, OSError):
        return None


def _prompt_repo() -> Path | None:
    while True:
        try:
            raw = input("Git repository root: ")
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            return None
        cleaned = _parse_path_arg(raw)
        if not cleaned:
            print("Repository path cannot be empty.", file=sys.stderr)
            continue
        try:
            return validate_project_root(Path(cleaned).expanduser())
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
        except OSError:
            print("Could not read the selected repository.", file=sys.stderr)


def _prompt_domain() -> str | None:
    print(_NGROK_DOMAIN_HINT, flush=True)
    while True:
        try:
            raw = input("ngrok domain: ")
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            return None
        try:
            return normalize_domain(raw)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)


def _resolve_repo(
    explicit_repo: Path | None,
    previous: DesktopSettings | None,
    *,
    interactive: bool,
    parser: argparse.ArgumentParser,
) -> Path | None:
    if explicit_repo is not None:
        try:
            return validate_project_root(explicit_repo)
        except ValueError as exc:
            parser.error(f"project_root: {exc}")
        except OSError:
            parser.error("Could not read the selected repository.")

    detected = _detect_git_root()
    if detected is not None:
        return detected

    if previous is not None:
        try:
            return validate_project_root(previous.project_root)
        except (ValueError, OSError):
            pass

    if interactive:
        return _prompt_repo()

    parser.error(
        "the following arguments are required: --repo (or run inside a Git repository)"
    )
    return None


def _resolve_domain(
    explicit_domain: str | None,
    previous: DesktopSettings | None,
    *,
    interactive: bool,
    parser: argparse.ArgumentParser,
) -> str | None:
    if explicit_domain is not None:
        try:
            return normalize_domain(explicit_domain)
        except ValueError as exc:
            parser.error(f"domain: {exc}")

    if previous is not None:
        return previous.domain

    if interactive:
        return _prompt_domain()

    parser.error("the following arguments are required: --domain")
    return None


def _restore_oauth_backup(
    oauth_state_path: Path, backup: bytes | None, *, rotate_auth: bool
) -> None:
    if rotate_auth and backup is not None:
        with suppress(OSError):
            oauth_state_path.write_bytes(backup)


def _launch_and_wait_online(
    state: _SessionState,
    candidate: DesktopSettings,
    *,
    rotate_auth: bool = False,
    extra_secrets: tuple[str, ...] = (),
) -> tuple[bool, str | None]:
    oauth_state_path = state.controller.oauth_state_path
    oauth_state_backup: bytes | None = None
    if rotate_auth:
        if oauth_state_path.is_file():
            try:
                oauth_state_backup = oauth_state_path.read_bytes()
            except OSError:
                return False, "Could not rotate persisted OAuth state."
        try:
            state.controller.clear_auth_state()
        except OSError:
            _restore_oauth_backup(
                oauth_state_path, oauth_state_backup, rotate_auth=True
            )
            return False, "Could not rotate persisted OAuth state."

    try:
        state.controller.start(candidate, wait=False, hot_toggle=True)
    except OSError:
        _restore_oauth_backup(
            oauth_state_path, oauth_state_backup, rotate_auth=rotate_auth
        )
        return False, "Could not start the LiveRepoMCP session."
    state.session_active = True

    while not state.stop_requested:
        status = state.controller.status()
        if status.error:
            _restore_oauth_backup(
                oauth_state_path, oauth_state_backup, rotate_auth=rotate_auth
            )
            return False, _redact_secrets(status.error, candidate, *extra_secrets)
        if status.tunnel == "online":
            try:
                save_settings(state.settings_path, candidate)
            except OSError:
                _restore_oauth_backup(
                    oauth_state_path, oauth_state_backup, rotate_auth=rotate_auth
                )
                return False, "Could not save the terminal session settings."
            state.settings = candidate
            return True, None
        sleep(_POLL_SECONDS)

    _restore_oauth_backup(oauth_state_path, oauth_state_backup, rotate_auth=rotate_auth)
    final_error = state.controller.status().error
    if final_error:
        return False, _redact_secrets(final_error, candidate, *extra_secrets)
    return False, None


def _restart_session(
    state: _SessionState, candidate: DesktopSettings, *, rotate_auth: bool = False
) -> tuple[bool, str | None]:
    if state.session_active:
        state.controller.stop()
        state.session_active = False
    old_secrets = (
        state.settings.oauth_client_secret.get_secret_value(),
        state.settings.owner_passcode.get_secret_value(),
    )
    return _launch_and_wait_online(
        state,
        candidate,
        rotate_auth=rotate_auth,
        extra_secrets=old_secrets,
    )


def _stdin_reader(
    stdin: TextIO, cmd_queue: Queue[str | None], stop_event: Event
) -> None:
    try:
        while not stop_event.is_set():
            line = stdin.readline()
            if line == "":
                cmd_queue.put(None)
                return
            cmd_queue.put(line)
    except (EOFError, KeyboardInterrupt, OSError, ValueError):
        cmd_queue.put(None)


def _print_prompt() -> None:
    print(_PROMPT, end="", flush=True)


def _write_mode_label(allow_write: bool) -> str:
    return "ON (apply_edits)" if allow_write else "OFF (read-only)"


def _print_startup_summary(settings: DesktopSettings) -> None:
    print(
        f"LiveRepoMCP is online.\n"
        f"Repo: {settings.project_root}\n"
        f"MCP URL: {build_public_url(settings)}\n"
        f"Write mode: {_write_mode_label(settings.allow_write)}\n"
        "OAuth credentials: hidden (use /show to reveal, /copy to copy)\n"
        "Type /help for commands.",
        flush=True,
    )


def _cmd_help() -> None:
    print(_HELP_TEXT, flush=True)


def _cmd_status(state: _SessionState) -> None:
    status = state.controller.status()
    lines = [
        f"Repo: {state.settings.project_root}",
        f"MCP URL: {build_public_url(state.settings)}",
        f"MCP Server: {status.server}",
        f"ngrok Tunnel: {status.tunnel}",
        f"Write mode: {_write_mode_label(state.settings.allow_write)}",
    ]
    if state.show_secrets:
        lines.extend(
            [
                f"OAuth Client ID: {state.settings.oauth_client_id}",
                f"OAuth Client Secret: {state.settings.oauth_client_secret.get_secret_value()}",
                f"Owner Passcode (/oauth/consent): {state.settings.owner_passcode.get_secret_value()}",
            ]
        )
    else:
        lines.extend(
            [
                "OAuth Client ID: [hidden]",
                "OAuth Client Secret: [hidden]",
                "Owner Passcode (/oauth/consent): [hidden]",
            ]
        )
    print("\n".join(lines), flush=True)


def _cmd_write(state: _SessionState, arg: str) -> None:
    mode = arg.strip().lower()
    if mode == "":
        new_val = not state.settings.allow_write
    elif mode == "on":
        new_val = True
    elif mode == "off":
        new_val = False
    else:
        print("Usage: /write [on|off]", flush=True)
        return

    updated = state.settings.model_copy(update={"allow_write": new_val})
    try:
        state.controller.set_write_enabled(new_val)
    except OSError:
        print("Could not update the live write toggle.", file=sys.stderr, flush=True)
        return
    try:
        save_settings(state.settings_path, updated)
    except OSError:
        state.settings = updated
        print(
            "Write mode updated for this session, but could not save settings.",
            file=sys.stderr,
            flush=True,
        )
        return
    state.settings = updated
    print(f"Write mode: {_write_mode_label(new_val)}", flush=True)


def _cmd_show(state: _SessionState, arg: str) -> None:
    if arg:
        print("Usage: /show", flush=True)
        return
    state.show_secrets = not state.show_secrets
    if state.show_secrets:
        print(
            "OAuth credentials visible:\n"
            f"  OAuth Client ID: {state.settings.oauth_client_id}\n"
            f"  OAuth Client Secret: {state.settings.oauth_client_secret.get_secret_value()}\n"
            f"  Owner Passcode (/oauth/consent): {state.settings.owner_passcode.get_secret_value()}",
            flush=True,
        )
    else:
        print("OAuth credentials hidden.", flush=True)


def _cmd_copy(state: _SessionState, arg: str) -> None:
    target = arg.strip().lower()
    targets = {
        "url": (build_public_url(state.settings), "MCP URL"),
        "id": (state.settings.oauth_client_id, "OAuth Client ID"),
        "secret": (
            state.settings.oauth_client_secret.get_secret_value(),
            "OAuth Client Secret",
        ),
        "pass": (
            state.settings.owner_passcode.get_secret_value(),
            "Owner Passcode",
        ),
    }
    if target not in targets:
        print(
            "Usage: /copy <url|id|secret|pass> (aliases: /curl, /cid, /csec, /cpass)",
            flush=True,
        )
        return
    value, label = targets[target]
    ok, err = copy_to_clipboard(value)
    if ok:
        print(f"Copied {label} to clipboard.", flush=True)
        return
    safe_err = _redact_secrets(err or "Clipboard unavailable.", state.settings, value)
    print(f"Could not copy {label}: {safe_err}", file=sys.stderr, flush=True)


def _cmd_pass(state: _SessionState, arg: str) -> tuple[bool, str | None]:
    new_pass = generate_owner_passcode() if not arg else arg
    try:
        candidate = DesktopSettings(
            project_root=state.settings.project_root,
            domain=state.settings.domain,
            port=state.settings.port,
            oauth_client_id=state.settings.oauth_client_id,
            oauth_client_secret=state.settings.oauth_client_secret,
            owner_passcode=SecretStr(new_pass),
            allowed_redirect_uris=list(state.settings.allowed_redirect_uris),
            allow_write=state.settings.allow_write,
        )
    except ValidationError as exc:
        issues = exc.errors(
            include_input=False, include_context=False, include_url=False
        )
        msg = "; ".join(issue["msg"] for issue in issues) or "Invalid owner passcode."
        if arg and arg not in _PASS_ERROR_VOCAB:
            msg = _redact_secrets(msg, state.settings, arg)
        else:
            msg = _redact_secrets(msg, state.settings)
        print(msg, file=sys.stderr, flush=True)
        return False, None
    except OSError:
        print(
            "Could not validate repository while updating passcode.",
            file=sys.stderr,
            flush=True,
        )
        return False, None

    print("Restarting session with updated Owner Passcode...", flush=True)
    ok, err = _restart_session(state, candidate, rotate_auth=False)
    if not ok:
        return True, err
    print("Owner Passcode updated and session restarted.", flush=True)
    return False, None


def _cmd_rotate(state: _SessionState, arg: str) -> tuple[bool, str | None]:
    if arg:
        print("Usage: /rotate", flush=True)
        return False, None
    candidate = state.settings.model_copy(
        update={
            "oauth_client_id": generate_client_id(),
            "oauth_client_secret": SecretStr(generate_client_secret()),
            "owner_passcode": SecretStr(generate_owner_passcode()),
        }
    )
    print("Rotating OAuth credentials and restarting session...", flush=True)
    ok, err = _restart_session(state, candidate, rotate_auth=True)
    if not ok:
        return True, err
    print(
        "OAuth credentials rotated and session restarted. Existing tokens were revoked.",
        flush=True,
    )
    return False, None


def _cmd_repo(state: _SessionState, arg: str) -> tuple[bool, str | None]:
    parsed = _parse_path_arg(arg)
    if not parsed:
        print("Usage: /repo <path>", flush=True)
        return False, None
    try:
        new_root = validate_project_root(Path(parsed).expanduser())
    except ValueError as exc:
        print(_redact_secrets(str(exc), state.settings), file=sys.stderr, flush=True)
        return False, None
    except OSError:
        print("Could not read the selected repository.", file=sys.stderr, flush=True)
        return False, None

    candidate = state.settings.model_copy(update={"project_root": new_root})
    print(f"Switching repository to {new_root} and restarting session...", flush=True)
    ok, err = _restart_session(state, candidate, rotate_auth=False)
    if not ok:
        return True, err
    print(f"Repository switched to {state.settings.project_root}.", flush=True)
    return False, None


def _execute_command(
    cmd: SlashCommand, state: _SessionState
) -> tuple[bool, str | None]:
    handlers = {
        "help": lambda: _cmd_help(),
        "status": lambda: _cmd_status(state),
        "write": lambda: _cmd_write(state, cmd.arg),
        "show": lambda: _cmd_show(state, cmd.arg),
        "copy": lambda: _cmd_copy(state, cmd.arg),
    }
    if cmd.name in handlers:
        handlers[cmd.name]()
        return False, None
    if cmd.name == "pass":
        return _cmd_pass(state, cmd.arg)
    if cmd.name == "rotate":
        return _cmd_rotate(state, cmd.arg)
    if cmd.name == "repo":
        return _cmd_repo(state, cmd.arg)
    if cmd.name in {"stop", "quit"}:
        return True, None
    print("Unknown command. Type /help for available commands.", flush=True)
    return False, None


def _run_non_interactive(state: _SessionState) -> str | None:
    if not state.stop_requested:
        print(build_public_url(state.settings), flush=True)
        mode_label = (
            "ENABLED (apply_edits)" if state.settings.allow_write else "READ-ONLY"
        )
        print(
            f"OAuth Client ID: {state.settings.oauth_client_id}\n"
            f"OAuth Client Secret: {state.settings.oauth_client_secret.get_secret_value()}\n"
            f"Owner Passcode (/oauth/consent): {state.settings.owner_passcode.get_secret_value()}\n"
            f"Write mode: {mode_label}",
            file=sys.stderr,
            flush=True,
        )
    while not state.stop_requested:
        status = state.controller.status()
        if status.error:
            return _redact_secrets(status.error, state.settings)
        sleep(_POLL_SECONDS)
    final_error = state.controller.status().error
    return _redact_secrets(final_error, state.settings) if final_error else None


def _drain_commands(
    state: _SessionState, cmd_queue: Queue[str | None]
) -> tuple[bool, str | None]:
    while not state.stop_requested:
        try:
            raw_line = cmd_queue.get_nowait()
        except Empty:
            return False, None
        if raw_line is None:
            print(flush=True)
            return True, None
        cmd = parse_slash_command(raw_line)
        if cmd is None:
            if not state.stop_requested and cmd_queue.empty():
                _print_prompt()
            continue
        should_exit, restart_error = _execute_command(cmd, state)
        if restart_error is not None:
            return True, restart_error
        if should_exit:
            return True, None
        post_status = state.controller.status()
        if post_status.error:
            return True, _redact_secrets(post_status.error, state.settings)
        if not state.stop_requested and cmd_queue.empty():
            _print_prompt()
    return True, None


def _run_interactive(state: _SessionState) -> str | None:
    _print_startup_summary(state.settings)
    cmd_queue: Queue[str | None] = Queue()
    reader_stop = Event()
    reader = Thread(
        target=_stdin_reader,
        args=(sys.stdin, cmd_queue, reader_stop),
        daemon=True,
    )
    reader.start()
    _print_prompt()
    try:
        while not state.stop_requested:
            status = state.controller.status()
            if status.error:
                print(flush=True)
                return _redact_secrets(status.error, state.settings)
            should_exit, err = _drain_commands(state, cmd_queue)
            if err is not None:
                return err
            if should_exit:
                return None
            sleep(_POLL_SECONDS)
    finally:
        reader_stop.set()
    final_error = state.controller.status().error
    return _redact_secrets(final_error, state.settings) if final_error else None


def _run_session(
    settings: DesktopSettings,
    settings_path: Path,
    *,
    rotate_auth: bool = False,
    interactive: bool = False,
) -> str | None:
    controller = SessionController(data_dir=settings_path.parent)
    state = _SessionState(
        controller=controller,
        settings=settings,
        settings_path=settings_path,
    )

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        state.stop_requested = True

    handlers = {
        sig: signal.signal(sig, request_stop) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        print(
            "Starting LiveRepoMCP (OAuth 2.1) and ngrok. Press Ctrl+C to stop.",
            file=sys.stderr,
        )
        ok, startup_error = _launch_and_wait_online(
            state, settings, rotate_auth=rotate_auth
        )
        if not ok:
            return startup_error
        if interactive:
            return _run_interactive(state)
        return _run_non_interactive(state)
    finally:
        try:
            if state.session_active:
                controller.stop()
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="live-repo-web",
        description="Share one Git worktree with a web MCP client via OAuth 2.1 and ngrok.",
    )
    parser.add_argument(
        "--repo", type=Path, default=None, help="Root of a Git worktree"
    )
    parser.add_argument("--domain", default=None, help="Your assigned ngrok domain")
    parser.add_argument(
        "--port", type=int, default=8000, help="Local port (default: 8000)"
    )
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
    return parser


def _apply_saved_reuse(
    candidate: DesktopSettings,
    previous: DesktopSettings | None,
    args: argparse.Namespace,
) -> DesktopSettings:
    same_target = (
        previous is not None
        and previous.project_root == candidate.project_root
        and previous.domain == candidate.domain
    )
    if not (same_target and previous is not None):
        return candidate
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
    return candidate.model_copy(update=updates)


def main(argv: Sequence[str] | None = None) -> int:
    """Validate CLI settings and run the OAuth 2.1 session in the foreground."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not (1 <= args.port <= 65535):
        parser.error("port: Input should be between 1 and 65535.")

    redirect_uris = list(DEFAULT_ALLOWED_REDIRECT_URIS)
    if args.redirect_uris:
        for pattern in args.redirect_uris:
            try:
                validate_redirect_uri_pattern(pattern)
            except ValueError as exc:
                parser.error(f"allowed_redirect_uris: {exc}")
        redirect_uris.extend(args.redirect_uris)

    interactive = _is_interactive()
    settings_path = desktop_data_dir() / "terminal-settings.json"
    previous = load_settings(settings_path)

    repo = _resolve_repo(args.repo, previous, interactive=interactive, parser=parser)
    if repo is None:
        return 0
    domain = _resolve_domain(
        args.domain, previous, interactive=interactive, parser=parser
    )
    if domain is None:
        return 0

    try:
        candidate = DesktopSettings(
            project_root=repo,
            domain=domain,
            port=args.port,
            oauth_client_id=generate_client_id(),
            oauth_client_secret=generate_client_secret(),
            owner_passcode=generate_owner_passcode(),
            allowed_redirect_uris=redirect_uris,
            allow_write=bool(args.allow_write),
        )
    except ValidationError as exc:
        issues = exc.errors(
            include_input=False, include_context=False, include_url=False
        )
        parser.error(
            "\n".join(f"{issue['loc'][0]}: {issue['msg']}" for issue in issues)
        )
    except OSError:
        parser.error("Could not read the selected repository.")

    candidate = _apply_saved_reuse(candidate, previous, args)
    error = _run_session(
        candidate,
        settings_path,
        rotate_auth=args.rotate_auth,
        interactive=interactive,
    )
    if error:
        print(error, file=sys.stderr)
        return 1
    return 0
