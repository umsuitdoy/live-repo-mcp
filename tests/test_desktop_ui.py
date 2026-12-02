"""Exercise the OAuth Desktop form, hot write toggle, and worker handoff."""

import subprocess
import time
from contextlib import suppress
from threading import Event, get_ident

import pytest

tk = pytest.importorskip("tkinter")

from live_repo_mcp import desktop_ui
from live_repo_mcp.desktop_config import build_public_url
from live_repo_mcp.desktop_runtime import SessionStatus


class _FakeController:
    def __init__(self):
        self.current = SessionStatus()
        self.starts = []
        self.stops = 0
        self.write_toggles = []
        self.cleared_auth = 0
        self.ui_thread = get_ident()

    def status(self):
        return self.current

    def start(self, settings):
        assert get_ident() != self.ui_thread
        self.starts.append(settings)
        self.current = SessionStatus(server="online", tunnel="online")

    def stop(self):
        assert get_ident() != self.ui_thread
        self.stops += 1
        self.current = SessionStatus()

    def set_write_enabled(self, enabled: bool):
        self.write_toggles.append(enabled)

    def clear_auth_state(self):
        self.cleared_auth += 1


@pytest.fixture
def root():
    try:
        window = tk.Tk()
    except tk.TclError:
        pytest.skip("A desktop display is required for Tkinter tests.")
    window.withdraw()
    try:
        yield window
    finally:
        with suppress(tk.TclError):
            window.destroy()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "demo"
    path.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=path, timeout=5, check=True)
    return path


def _wait(root, condition):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        root.update()
        if condition():
            return
        time.sleep(0.01)
    pytest.fail("Tkinter did not reach the expected state.")


def _window_closed(root):
    with suppress(tk.TclError):
        return not root.winfo_exists()
    return True


def test_desktop_form_oauth_hot_toggle_start_stop_and_persist(
    root, repo, tmp_path, monkeypatch
):
    controller = _FakeController()
    path = tmp_path / "profile" / "settings.json"
    window = desktop_ui.DesktopWindow(root, controller, path)
    assert not controller.starts
    assert window.allow_write.get() is False

    subfolder = repo / "src"
    subfolder.mkdir()
    monkeypatch.setattr(
        desktop_ui.filedialog, "askdirectory", lambda **_: str(subfolder)
    )
    window._choose_directory()
    window.fields["domain"].set("https://demo.example/")
    window.fields["port"].set("8181")
    window.start()
    _wait(
        root,
        lambda: (
            "subdirectory" in window.field_errors["project_root"].get()
            and window._start_button.instate(["!disabled"])
        ),
    )
    assert not controller.starts

    window.fields["project_root"].set(str(repo))
    assert str(window._secret_entries["oauth_client_secret"].cget("show")) == "*"
    assert str(window._secret_entries["owner_passcode"].cget("show")) == "*"
    window.visible.set(True)
    window._toggle_visibility()
    assert str(window._secret_entries["oauth_client_secret"].cget("show")) == ""

    clipboard = []
    monkeypatch.setattr(root, "clipboard_clear", clipboard.clear)
    monkeypatch.setattr(root, "clipboard_append", clipboard.append)
    window._copy_url()
    assert clipboard == ["https://demo.example/mcp"]

    window.start()
    _wait(root, lambda: window.tunnel_status.get() == "Online")
    assert controller.starts[0].port == 8181
    assert controller.starts[0].allow_write is False
    assert all(entry.instate(["readonly"]) for entry in window._session_entries)
    assert all(button.instate(["disabled"]) for button in window._session_buttons)
    # Copy buttons for Client ID, Client Secret, and Owner Passcode stay usable while Online
    window.visible.set(False)
    window._toggle_visibility()
    for field_name, label in (
        ("oauth_client_id", "OAuth Client ID"),
        ("oauth_client_secret", "OAuth Client Secret"),
        ("owner_passcode", "Owner Passcode"),
    ):
        btn = window._copy_buttons[field_name]
        assert btn.instate(["!disabled"])
        btn.invoke()
        assert clipboard == [window.fields[field_name].get()]
        assert window.notice.get() == f"Copied {label}."
    # Hot Toggle remains enabled while Online
    assert window._write_toggle.instate(["!disabled"])

    # Flip Hot Toggle ON while running -> live update + persisted for next launch
    window.allow_write.set(True)
    window._toggle_write_mode()
    assert controller.write_toggles == [True]
    assert "ON" in window.write_badge.get()
    persisted_live = desktop_ui.load_settings(path)
    assert persisted_live is not None and persisted_live.allow_write is True

    window.stop()
    _wait(root, lambda: window._start_button.instate(["!disabled"]))
    assert controller.stops == 1

    old_secret = window.fields["oauth_client_secret"].get()
    window._rotate_oauth()
    assert window.fields["oauth_client_secret"].get() != old_secret
    assert "revokes previous tokens" in window.rotation_notice.get()
    window.close()
    _wait(root, lambda: _window_closed(root))

    persisted = desktop_ui.load_settings(path)
    assert persisted is not None
    assert build_public_url(persisted) == "https://demo.example/mcp"
    assert persisted.oauth_client_secret.get_secret_value() != old_secret
    assert persisted.allow_write is True


def test_close_during_pending_start_never_launches(root, repo, tmp_path, monkeypatch):
    controller = _FakeController()
    begun = Event()
    release = Event()
    save = desktop_ui.save_settings

    def slow_save(path, settings):
        begun.set()
        assert release.wait(5)
        save(path, settings)

    monkeypatch.setattr(desktop_ui, "save_settings", slow_save)
    window = desktop_ui.DesktopWindow(root, controller, tmp_path / "settings.json")
    window.fields["project_root"].set(str(repo))
    window.fields["domain"].set("demo.example")
    window.start()
    try:
        _wait(root, begun.is_set)
        window.close()
        root.update()
        assert not _window_closed(root)
        assert not controller.starts
    finally:
        release.set()
    _wait(root, lambda: _window_closed(root))
    assert not controller.starts
    assert controller.stops == 1
