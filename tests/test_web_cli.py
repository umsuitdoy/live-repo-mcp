import io
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from live_repo_mcp import _clipboard, web_cli
from live_repo_mcp.desktop_config import build_public_url, load_settings
from live_repo_mcp.desktop_runtime import SessionController, SessionStatus


class _FakeTtyStdin(io.StringIO):
    def isatty(self) -> bool:
        return True


class _BlockingTtyStdin:
    def __init__(self, unblock: Event) -> None:
        self._unblock = unblock

    def isatty(self) -> bool:
        return True

    def readline(self) -> str:
        self._unblock.wait(timeout=5)
        return ""


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--quiet", str(path)], check=True, timeout=5)
    return path.resolve()


@pytest.fixture
def terminal(tmp_path, monkeypatch):
    repo = _init_git_repo(tmp_path / "repo with spaces")
    data_dir = tmp_path / "private"
    monkeypatch.setattr(web_cli, "desktop_data_dir", lambda: data_dir)
    controller = Mock(spec=SessionController)
    controller.oauth_state_path = data_dir / "oauth-state.json"
    controller.status.return_value = SessionStatus("online", "online")
    monkeypatch.setattr(web_cli, "SessionController", lambda **kwargs: controller)
    monkeypatch.setattr(web_cli, "sleep", lambda _: signal.raise_signal(signal.SIGINT))
    return (
        ["--repo", str(repo), "--domain", "example.ngrok-free.app"],
        data_dir,
        controller,
    )


@pytest.fixture
def interactive_env(tmp_path, monkeypatch):
    repo = _init_git_repo(tmp_path / "repo with spaces")
    data_dir = tmp_path / "private"
    monkeypatch.setattr(web_cli, "desktop_data_dir", lambda: data_dir)
    controller = Mock(spec=SessionController)
    controller.oauth_state_path = data_dir / "oauth-state.json"
    controller.status.return_value = SessionStatus("online", "online")
    monkeypatch.setattr(web_cli, "SessionController", lambda **kwargs: controller)
    monkeypatch.setattr(web_cli, "sleep", lambda _: time.sleep(0.01))
    return repo, data_dir, controller


def test_prints_clean_url_reuses_oauth_and_persists_allow_write(terminal, capsys):
    args, _, controller = terminal
    assert web_cli.main(args) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "https://example.ngrok-free.app/mcp"
    assert "Write mode: READ-ONLY" in captured.err
    first_settings = controller.start.call_args.args[0]
    assert first_settings.allow_write is False
    assert controller.start.call_args.kwargs == {"wait": False, "hot_toggle": True}
    controller.stop.assert_called_once_with()

    # Reuse credentials + enable write -> persisted ON for subsequent runs
    assert web_cli.main([*args, "--port", "8001", "--allow-write"]) == 0
    captured2 = capsys.readouterr()
    assert "Write mode: ENABLED (apply_edits)" in captured2.err
    second_settings = controller.start.call_args.args[0]
    assert second_settings.port == 8001
    assert second_settings.oauth_client_id == first_settings.oauth_client_id
    assert (
        second_settings.oauth_client_secret.get_secret_value()
        == first_settings.oauth_client_secret.get_secret_value()
    )
    assert second_settings.allow_write is True

    # Next run without flags remembers allow_write=True
    assert web_cli.main(args) == 0
    capsys.readouterr()
    third_settings = controller.start.call_args.args[0]
    assert third_settings.allow_write is True

    # --read-only turns it back OFF and persists False
    assert web_cli.main([*args, "--read-only"]) == 0
    capsys.readouterr()
    fourth_settings = controller.start.call_args.args[0]
    assert fourth_settings.allow_write is False

    # --rotate-auth rotates secret & passcode
    assert web_cli.main([*args, "--rotate-auth"]) == 0
    capsys.readouterr()
    rotated = controller.start.call_args.args[0]
    assert (
        rotated.oauth_client_secret.get_secret_value()
        != first_settings.oauth_client_secret.get_secret_value()
    )
    assert (
        rotated.owner_passcode.get_secret_value()
        != first_settings.owner_passcode.get_secret_value()
    )


def test_early_interrupt_stops_session_without_printing_url(terminal, capsys):
    args, data_dir, controller = terminal
    controller.status.side_effect = [SessionStatus(server="starting"), SessionStatus()]
    original_handler = signal.getsignal(signal.SIGINT)

    assert web_cli.main(args) == 0
    assert not capsys.readouterr().out
    assert not (data_dir / "terminal-settings.json").exists()
    controller.stop.assert_called_once_with()
    assert signal.getsignal(signal.SIGINT) is original_handler


def test_startup_failure_preserves_previous_settings_and_oauth_state(terminal, capsys):
    args, data_dir, controller = terminal
    assert web_cli.main(args) == 0
    capsys.readouterr()
    settings_path = data_dir / "terminal-settings.json"
    previous_settings = settings_path.read_bytes()
    controller.oauth_state_path.write_text('{"tokens": {}}', encoding="utf-8")
    controller.status.return_value = SessionStatus(error="ngrok did not start")

    assert web_cli.main([*args, "--rotate-auth"]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "ngrok did not start" in captured.err
    assert settings_path.read_bytes() == previous_settings
    assert controller.oauth_state_path.read_text(encoding="utf-8") == '{"tokens": {}}'


def test_smart_defaults_cwd_git_and_saved_fallback(tmp_path, monkeypatch, capsys):
    repo1 = _init_git_repo(tmp_path / "repo1")
    repo2 = _init_git_repo(tmp_path / "repo2")
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    data_dir = tmp_path / "private"
    monkeypatch.setattr(web_cli, "desktop_data_dir", lambda: data_dir)
    controller = Mock(spec=SessionController)
    controller.oauth_state_path = data_dir / "oauth-state.json"
    controller.status.return_value = SessionStatus("online", "online")
    monkeypatch.setattr(web_cli, "SessionController", lambda **kwargs: controller)
    monkeypatch.setattr(web_cli, "sleep", lambda _: signal.raise_signal(signal.SIGINT))

    # First run inside repo1 with explicit domain saves both
    monkeypatch.chdir(repo1)
    assert web_cli.main(["--domain", "saved-demo.ngrok-free.app", "--allow-write"]) == 0
    capsys.readouterr()
    first = controller.start.call_args.args[0]
    assert first.project_root == repo1
    assert first.domain == "saved-demo.ngrok-free.app"
    assert first.allow_write is True

    # Run inside non-git dir with no flags -> falls back to saved repo1 & domain and reuses creds
    monkeypatch.chdir(non_git)
    assert web_cli.main([]) == 0
    capsys.readouterr()
    second = controller.start.call_args.args[0]
    assert second.project_root == repo1
    assert second.domain == "saved-demo.ngrok-free.app"
    assert second.oauth_client_id == first.oauth_client_id
    assert second.allow_write is True

    # Run inside repo2 subdir with no flags -> CWD git root overrides saved repo1, domain reused
    sub = repo2 / "nested"
    sub.mkdir()
    monkeypatch.chdir(sub)
    assert web_cli.main([]) == 0
    capsys.readouterr()
    third = controller.start.call_args.args[0]
    assert third.project_root == repo2
    assert third.domain == "saved-demo.ngrok-free.app"
    assert third.oauth_client_id != first.oauth_client_id
    assert third.allow_write is False


def test_non_tty_missing_repo_or_domain_fails_cleanly(tmp_path, monkeypatch):
    non_git = tmp_path / "not_git"
    non_git.mkdir()
    repo = _init_git_repo(tmp_path / "repo")
    monkeypatch.setattr(web_cli, "desktop_data_dir", lambda: tmp_path / "private")

    monkeypatch.chdir(non_git)
    with pytest.raises(SystemExit) as exc_repo:
        web_cli.main([])
    assert exc_repo.value.code == 2

    monkeypatch.chdir(repo)
    with pytest.raises(SystemExit) as exc_domain:
        web_cli.main([])
    assert exc_domain.value.code == 2


def test_interactive_first_run_setup_prompts_and_retries(tmp_path, monkeypatch, capsys):
    repo = _init_git_repo(tmp_path / "first repo")
    non_git = tmp_path / "outside"
    non_git.mkdir()
    data_dir = tmp_path / "private"
    monkeypatch.chdir(non_git)
    monkeypatch.setattr(web_cli, "desktop_data_dir", lambda: data_dir)

    controller = Mock(spec=SessionController)
    controller.oauth_state_path = data_dir / "oauth-state.json"
    controller.status.return_value = SessionStatus("online", "online")
    monkeypatch.setattr(web_cli, "SessionController", lambda **kwargs: controller)
    monkeypatch.setattr(web_cli, "sleep", lambda _: time.sleep(0.01))

    fake_stdin = _FakeTtyStdin(
        f'"{non_git}"\n'
        f'"{repo}"\n'
        "http://bad.example.com\n"
        "https://fresh-app.ngrok-free.app/\n"
        "/stop\n"
    )
    monkeypatch.setattr(sys, "stdin", fake_stdin)

    assert web_cli.main([]) == 0
    captured = capsys.readouterr()
    assert "https://dashboard.ngrok.com/domains" in captured.out
    assert "not inside a Git repository" in captured.err
    assert "Only HTTPS URLs" in captured.err
    started = controller.start.call_args.args[0]
    assert started.project_root == repo
    assert started.domain == "fresh-app.ngrok-free.app"
    assert controller.start.call_args.kwargs == {"wait": False, "hot_toggle": True}


@pytest.mark.parametrize("error_cls", [EOFError, KeyboardInterrupt])
def test_interactive_first_run_exits_cleanly_on_abort(tmp_path, monkeypatch, error_cls):
    non_git = tmp_path / "outside"
    non_git.mkdir()
    monkeypatch.chdir(non_git)
    monkeypatch.setattr(web_cli, "desktop_data_dir", lambda: tmp_path / "private")
    monkeypatch.setattr(sys, "stdin", _FakeTtyStdin(""))
    monkeypatch.setattr("builtins.input", Mock(side_effect=error_cls))
    controller_factory = Mock()
    monkeypatch.setattr(web_cli, "SessionController", controller_factory)

    assert web_cli.main([]) == 0
    controller_factory.assert_not_called()


def test_parse_slash_command_cases():
    assert web_cli.parse_slash_command("") is None
    assert web_cli.parse_slash_command("   \t\n") is None
    assert web_cli.parse_slash_command("hello") == web_cli.SlashCommand("unknown")
    assert web_cli.parse_slash_command("/nope") == web_cli.SlashCommand("unknown")
    assert web_cli.parse_slash_command("/HELP") == web_cli.SlashCommand("help")
    assert web_cli.parse_slash_command("  /Status  ") == web_cli.SlashCommand("status")
    assert web_cli.parse_slash_command("/WRITE on") == web_cli.SlashCommand(
        "write", "on"
    )
    assert web_cli.parse_slash_command("/CURL") == web_cli.SlashCommand("copy", "url")
    assert web_cli.parse_slash_command("/cid") == web_cli.SlashCommand("copy", "id")
    assert web_cli.parse_slash_command("/csec") == web_cli.SlashCommand(
        "copy", "secret"
    )
    assert web_cli.parse_slash_command("/cpass") == web_cli.SlashCommand("copy", "pass")
    assert web_cli.parse_slash_command("/curl extra") == web_cli.SlashCommand(
        "copy", "url extra"
    )
    assert web_cli.parse_slash_command(
        r'/repo "E:\work dir\my repo"'
    ) == web_cli.SlashCommand("repo", r'"E:\work dir\my repo"')
    assert web_cli._parse_path_arg(r'"E:\work dir\my repo"') == r"E:\work dir\my repo"
    assert web_cli._parse_path_arg(r"'C:\Users\dev'") == r"C:\Users\dev"


def test_interactive_help_status_write_show_and_stop(
    interactive_env, monkeypatch, capsys
):
    repo, data_dir, controller = interactive_env
    fake_stdin = _FakeTtyStdin(
        "/help\n"
        "/status\n"
        "/write\n"
        "/status\n"
        "/write off\n"
        "/write on\n"
        "/write off\n"
        "/write invalid\n"
        "/show\n"
        "/status\n"
        "/show\n"
        "/status\n"
        "/bogus\n"
        "/quit\n"
    )
    monkeypatch.setattr(sys, "stdin", fake_stdin)

    assert web_cli.main(["--repo", str(repo), "--domain", "demo.ngrok-free.app"]) == 0
    captured = capsys.readouterr()

    settings = controller.start.call_args.args[0]
    secret = settings.oauth_client_secret.get_secret_value()
    passcode = settings.owner_passcode.get_secret_value()
    cid = settings.oauth_client_id

    assert "LiveRepoMCP is online." in captured.out
    assert "live-repo> " in captured.out
    assert "Type /help for commands." in captured.out
    assert "/curl, /cid, /csec, /cpass" in captured.out
    assert "Usage: /write [on|off]" in captured.out
    assert "Unknown command. Type /help for available commands." in captured.out
    assert "OAuth credentials hidden." in captured.out
    assert cid in captured.out
    assert secret in captured.out
    assert passcode in captured.out
    assert [c.args for c in controller.set_write_enabled.call_args_list] == [
        (True,),
        (False,),
        (True,),
        (False,),
    ]

    persisted = load_settings(data_dir / "terminal-settings.json")
    assert persisted is not None
    assert persisted.allow_write is False
    controller.stop.assert_called_once_with()


def test_interactive_masked_status_and_copy_never_leak_secrets(
    interactive_env, monkeypatch, capsys
):
    repo, _, controller = interactive_env
    copied: list[str] = []
    monkeypatch.setattr(
        web_cli, "copy_to_clipboard", lambda val: (copied.append(val) or True, None)
    )

    fake_stdin = _FakeTtyStdin(
        "/status\n"
        "/copy url\n"
        "/copy id\n"
        "/copy secret\n"
        "/copy pass\n"
        "/curl\n"
        "/cid\n"
        "/csec\n"
        "/cpass\n"
        "/copy nope\n"
        "/stop\n"
    )
    monkeypatch.setattr(sys, "stdin", fake_stdin)

    assert web_cli.main(["--repo", str(repo), "--domain", "demo.ngrok-free.app"]) == 0
    captured = capsys.readouterr()

    settings = controller.start.call_args.args[0]
    url = build_public_url(settings)
    cid = settings.oauth_client_id
    csec = settings.oauth_client_secret.get_secret_value()
    cpass = settings.owner_passcode.get_secret_value()

    assert copied == [url, cid, csec, cpass, url, cid, csec, cpass]
    assert "Copied MCP URL to clipboard." in captured.out
    assert "Copied OAuth Client Secret to clipboard." in captured.out
    assert "Usage: /copy" in captured.out
    assert cid not in captured.out
    assert csec not in captured.out
    assert cpass not in captured.out
    assert csec not in captured.err
    assert cpass not in captured.err


def test_interactive_copy_error_redacts_secrets(interactive_env, monkeypatch, capsys):
    repo, _, controller = interactive_env

    def fail_copy(val: str) -> tuple[bool, str | None]:
        return False, f"clipboard error for {val}"

    monkeypatch.setattr(web_cli, "copy_to_clipboard", fail_copy)
    monkeypatch.setattr(sys, "stdin", _FakeTtyStdin("/csec\n/stop\n"))

    assert web_cli.main(["--repo", str(repo), "--domain", "demo.ngrok-free.app"]) == 0
    captured = capsys.readouterr()
    settings = controller.start.call_args.args[0]
    csec = settings.oauth_client_secret.get_secret_value()
    assert "[secret redacted]" in captured.err
    assert csec not in captured.err
    assert csec not in captured.out


def test_interactive_pass_valid_invalid_and_empty(interactive_env, monkeypatch, capsys):
    repo, data_dir, controller = interactive_env
    fake_stdin = _FakeTtyStdin(
        "/pass short\n"
        "/pass bad_pass!@#12345\n"
        "/pass custom_passcode_1234\n"
        "/pass\n"
        "/stop\n"
    )
    monkeypatch.setattr(sys, "stdin", fake_stdin)

    assert web_cli.main(["--repo", str(repo), "--domain", "demo.ngrok-free.app"]) == 0
    captured = capsys.readouterr()

    assert "at least 12 characters" in captured.err
    assert "URL-safe characters" in captured.err
    assert "short" not in captured.err
    assert "bad_pass!@#12345" not in captured.err

    # Initial start + /pass custom + /pass random = 3 starts, 3 stops
    assert controller.start.call_count == 3
    assert controller.stop.call_count == 3
    second = controller.start.call_args_list[1].args[0]
    third = controller.start.call_args_list[2].args[0]
    assert second.owner_passcode.get_secret_value() == "custom_passcode_1234"
    assert third.owner_passcode.get_secret_value() != "custom_passcode_1234"

    persisted = load_settings(data_dir / "terminal-settings.json")
    assert persisted is not None
    assert (
        persisted.owner_passcode.get_secret_value()
        == third.owner_passcode.get_secret_value()
    )


def test_interactive_pass_restart_failure_preserves_saved_settings(
    interactive_env, monkeypatch, capsys
):
    repo, data_dir, controller = interactive_env

    def on_start(settings, **_kwargs):
        if settings.owner_passcode.get_secret_value() == "failed_restart_pass_123":
            controller.status.return_value = SessionStatus(error="restart failed")
        else:
            controller.status.return_value = SessionStatus("online", "online")

    controller.start.side_effect = on_start
    monkeypatch.setattr(sys, "stdin", _FakeTtyStdin("/pass failed_restart_pass_123\n"))

    assert web_cli.main(["--repo", str(repo), "--domain", "demo.ngrok-free.app"]) == 1
    captured = capsys.readouterr()
    assert "restart failed" in captured.err
    persisted = load_settings(data_dir / "terminal-settings.json")
    assert persisted is not None
    assert persisted.owner_passcode.get_secret_value() != "failed_restart_pass_123"


def test_interactive_rotate_success_and_failure_restores_backup(
    interactive_env, monkeypatch, capsys
):
    repo, data_dir, controller = interactive_env
    controller.oauth_state_path.parent.mkdir(parents=True, exist_ok=True)
    controller.oauth_state_path.write_text('{"tokens": {"a": 1}}', encoding="utf-8")
    controller.clear_auth_state.side_effect = lambda: (
        controller.oauth_state_path.unlink(missing_ok=True)
    )

    monkeypatch.setattr(sys, "stdin", _FakeTtyStdin("/rotate\n/stop\n"))
    assert web_cli.main(["--repo", str(repo), "--domain", "demo.ngrok-free.app"]) == 0
    capsys.readouterr()

    assert controller.clear_auth_state.call_count == 1
    assert controller.start.call_count == 2
    initial = controller.start.call_args_list[0].args[0]
    rotated = controller.start.call_args_list[1].args[0]
    assert rotated.oauth_client_id != initial.oauth_client_id
    assert (
        rotated.oauth_client_secret.get_secret_value()
        != initial.oauth_client_secret.get_secret_value()
    )
    assert (
        rotated.owner_passcode.get_secret_value()
        != initial.owner_passcode.get_secret_value()
    )

    # Failure during /rotate must restore oauth-state.json backup & keep settings
    settings_before = (data_dir / "terminal-settings.json").read_bytes()
    controller.oauth_state_path.write_text('{"tokens": {"keep": 2}}', encoding="utf-8")
    controller.start.reset_mock()
    controller.clear_auth_state.reset_mock()

    def start_side_effect(_settings, **_kwargs):
        if controller.start.call_count == 2:
            controller.status.return_value = SessionStatus(error="rotate failed")
        else:
            controller.status.return_value = SessionStatus("online", "online")

    controller.start.side_effect = start_side_effect
    monkeypatch.setattr(sys, "stdin", _FakeTtyStdin("/rotate\n"))

    assert web_cli.main(["--repo", str(repo), "--domain", "demo.ngrok-free.app"]) == 1
    captured = capsys.readouterr()
    assert "rotate failed" in captured.err
    assert (
        controller.oauth_state_path.read_text(encoding="utf-8")
        == '{"tokens": {"keep": 2}}'
    )
    assert (data_dir / "terminal-settings.json").read_bytes() == settings_before


def test_interactive_repo_switch_quotes_and_invalid_keeps_session(
    interactive_env, tmp_path, monkeypatch, capsys
):
    repo1, data_dir, controller = interactive_env
    repo2 = _init_git_repo(tmp_path / "second repo with spaces")
    not_git = tmp_path / "not_git"
    not_git.mkdir()

    fake_stdin = _FakeTtyStdin(f"/repo \"{not_git}\"\n/repo '{repo2}'\n/stop\n")
    monkeypatch.setattr(sys, "stdin", fake_stdin)

    assert (
        web_cli.main(
            ["--repo", str(repo1), "--domain", "demo.ngrok-free.app", "--allow-write"]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "not inside a Git repository" in captured.err
    assert controller.start.call_count == 2
    assert controller.stop.call_count == 2
    first = controller.start.call_args_list[0].args[0]
    second = controller.start.call_args_list[1].args[0]
    assert second.project_root == repo2
    assert second.oauth_client_id == first.oauth_client_id
    assert (
        second.oauth_client_secret.get_secret_value()
        == first.oauth_client_secret.get_secret_value()
    )
    assert second.allow_write is True

    persisted = load_settings(data_dir / "terminal-settings.json")
    assert persisted is not None
    assert persisted.project_root == repo2


def test_interactive_crash_exits_promptly_without_hanging_on_stdin(
    interactive_env, monkeypatch, capsys
):
    repo, _, controller = interactive_env
    unblock = Event()
    monkeypatch.setattr(sys, "stdin", _BlockingTtyStdin(unblock))

    polls = 0

    def status_side_effect() -> SessionStatus:
        nonlocal polls
        polls += 1
        if polls <= 2:
            return SessionStatus("online", "online")
        settings = controller.start.call_args.args[0]
        return SessionStatus(
            server="stopped",
            tunnel="stopped",
            error=(
                f"ngrok crashed with secret={settings.oauth_client_secret.get_secret_value()} "
                f"pass={settings.owner_passcode.get_secret_value()}"
            ),
        )

    controller.status.side_effect = status_side_effect
    started_at = time.monotonic()
    try:
        rc = web_cli.main(["--repo", str(repo), "--domain", "demo.ngrok-free.app"])
    finally:
        unblock.set()
    elapsed = time.monotonic() - started_at

    assert rc == 1
    assert elapsed < 2.0
    captured = capsys.readouterr()
    settings = controller.start.call_args.args[0]
    assert "ngrok crashed" in captured.err
    assert "[secret redacted]" in captured.err
    assert settings.oauth_client_secret.get_secret_value() not in captured.err
    assert settings.owner_passcode.get_secret_value() not in captured.err
    controller.stop.assert_called_once_with()


def test_interactive_eof_stops_cleanly(interactive_env, monkeypatch):
    repo, _, controller = interactive_env
    monkeypatch.setattr(sys, "stdin", _FakeTtyStdin("/status\n"))
    assert web_cli.main(["--repo", str(repo), "--domain", "demo.ngrok-free.app"]) == 0
    controller.stop.assert_called_once_with()


def test_clipboard_windows_clip_and_tkinter_fallback(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(_clipboard.subprocess, "run", fake_run)
    assert _clipboard.copy_to_clipboard("secret-value") == (True, None)
    assert calls[0][0] == ["clip"]
    assert calls[0][1]["shell"] is False
    assert calls[0][1]["timeout"] == 5
    assert calls[0][1]["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)

    # Failure in clip -> fallback to tkinter and always destroy root
    events = []

    class FakeRoot:
        def withdraw(self):
            events.append("withdraw")

        def clipboard_clear(self):
            events.append("clear")

        def clipboard_append(self, value):
            events.append(("append", value))

        def update(self):
            events.append("update")

        def destroy(self):
            events.append("destroy")

    monkeypatch.setattr(
        _clipboard.subprocess, "run", Mock(side_effect=FileNotFoundError)
    )
    monkeypatch.setattr(
        _clipboard, "tk", SimpleNamespace(Tk=FakeRoot, TclError=RuntimeError)
    )
    assert _clipboard.copy_to_clipboard("tk-secret") == (True, None)
    assert events == [
        "withdraw",
        "clear",
        ("append", "tk-secret"),
        "update",
        "destroy",
    ]

    # Destroy must still run if tkinter raises TclError
    events.clear()

    class BrokenRoot(FakeRoot):
        def clipboard_append(self, value):
            raise RuntimeError(f"tk error for {value}")

    monkeypatch.setattr(
        _clipboard, "tk", SimpleNamespace(Tk=BrokenRoot, TclError=RuntimeError)
    )
    ok, reason = _clipboard.copy_to_clipboard("tk-broken-secret")
    assert ok is False
    assert reason is not None
    assert "tk-broken-secret" not in reason
    assert "destroy" in events


def test_clipboard_macos_posix_and_error_redaction(monkeypatch):
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(sys, "platform", "darwin")
    seen_cmds = []

    def mac_run(cmd, **kwargs):
        seen_cmds.append(cmd)
        assert kwargs["shell"] is False
        assert kwargs["timeout"] == 5
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(_clipboard.subprocess, "run", mac_run)
    assert _clipboard.copy_to_clipboard("abc") == (True, None)
    assert seen_cmds == [["pbcopy"]]

    # Linux cascade: wl-copy missing, xclip non-zero, xsel succeeds
    monkeypatch.setattr(sys, "platform", "linux")
    linux_cmds = []

    def linux_run(cmd, **_kwargs):
        linux_cmds.append(cmd)
        if cmd[0] == "wl-copy":
            raise FileNotFoundError
        if cmd[0] == "xclip":
            return SimpleNamespace(returncode=1)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(_clipboard.subprocess, "run", linux_run)
    assert _clipboard.copy_to_clipboard("abc") == (True, None)
    assert linux_cmds == [
        ["wl-copy"],
        ["xclip", "-selection", "clipboard"],
        ["xsel", "--clipboard", "--input"],
    ]

    # Timeout + unavailable tk -> safe error without secret text
    monkeypatch.setattr(
        _clipboard.subprocess,
        "run",
        Mock(side_effect=subprocess.TimeoutExpired(["wl-copy"], 5)),
    )
    monkeypatch.setattr(_clipboard, "tk", None)
    ok, reason = _clipboard.copy_to_clipboard("top-secret-never-leak")
    assert ok is False
    assert reason is not None
    assert "top-secret-never-leak" not in reason
