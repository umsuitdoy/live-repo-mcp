import signal
import subprocess
from unittest.mock import Mock

import pytest

from rmr import web_cli
from rmr.desktop_runtime import SessionController, SessionStatus


@pytest.fixture
def terminal(tmp_path, monkeypatch):
    repo = tmp_path / "repo with spaces"
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True, timeout=5)
    data_dir = tmp_path / "private"
    monkeypatch.setattr(web_cli, "desktop_data_dir", lambda: data_dir)
    controller = Mock(spec=SessionController)
    controller.oauth_state_path = data_dir / "oauth-state.json"
    controller.status.return_value = SessionStatus("online", "online")
    monkeypatch.setattr(web_cli, "SessionController", lambda **kwargs: controller)
    monkeypatch.setattr(web_cli, "sleep", lambda _: signal.raise_signal(signal.SIGINT))
    return ["--repo", str(repo), "--domain", "example.ngrok-free.app"], data_dir, controller


def test_prints_clean_url_reuses_oauth_and_persists_allow_write(terminal, capsys):
    args, _, controller = terminal
    assert web_cli.main(args) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "https://example.ngrok-free.app/mcp"
    assert "Write mode: READ-ONLY" in captured.err
    first_settings = controller.start.call_args.args[0]
    assert first_settings.allow_write is False
    assert controller.start.call_args.kwargs == {"wait": False, "hot_toggle": False}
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
