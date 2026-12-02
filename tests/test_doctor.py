"""Unit tests for `live-repo doctor` environment diagnostics and `live-repo` CLI dispatcher."""

from __future__ import annotations

import importlib.util
import io
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_repo_mcp import cli, doctor


def _make_subprocess_mock(
    *,
    git_rc: int = 0,
    git_out: str = "git version 2.47.0\n",
    ngrok_ver_rc: int = 0,
    ngrok_ver_out: str = "ngrok version 3.19.0\n",
    ngrok_cfg_rc: int = 0,
    ngrok_cfg_out: str = "Valid configuration file\n",
    ngrok_cfg_err: str = "",
    recorded_calls: list[tuple[list[str], dict[str, object]]] | None = None,
):
    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if recorded_calls is not None:
            recorded_calls.append((list(cmd), dict(kwargs)))
        exe = Path(cmd[0]).stem.lower()
        if exe == "git" and cmd[1:] == ["--version"]:
            return subprocess.CompletedProcess(cmd, git_rc, git_out, "")
        if exe == "ngrok" and cmd[1:] == ["version"]:
            return subprocess.CompletedProcess(cmd, ngrok_ver_rc, ngrok_ver_out, "")
        if exe == "ngrok" and cmd[1:] == ["config", "check"]:
            return subprocess.CompletedProcess(
                cmd, ngrok_cfg_rc, ngrok_cfg_out, ngrok_cfg_err
            )
        raise AssertionError(f"Unexpected command: {cmd!r}")

    return fake_run


def _mock_all_tools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **subproc_kwargs):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".codegraph").mkdir(parents=True)
    (repo / ".codegraph" / "codegraph.db").write_bytes(b"sqlite")

    tool_map = {
        "git": "/usr/bin/git",
        "ngrok": "/usr/bin/ngrok",
        "rg": "/usr/bin/rg",
        "sg": "/usr/bin/sg",
        "codegraph": "/usr/bin/codegraph",
    }
    monkeypatch.setattr(shutil, "which", lambda name: tool_map.get(name))
    monkeypatch.setattr(
        subprocess, "run", _make_subprocess_mock(**subproc_kwargs)
    )
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name: object() if name == "tkinter" else None
    )
    monkeypatch.setattr(Path, "cwd", classmethod(lambda cls: repo))
    return repo


def test_doctor_all_tools_present(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys):
    recorded: list[tuple[list[str], dict[str, object]]] = []
    _mock_all_tools(monkeypatch, tmp_path, recorded_calls=recorded)

    rc = doctor.main([])

    out = capsys.readouterr().out
    assert rc == 0
    assert "LiveRepoMCP Environment Check" in out
    assert "All required dependencies are ready." in out
    assert "live-repo-desktop" in out
    assert out.count("✅") == 6
    assert "❌" not in out
    assert "⚪" not in out
    assert "git version 2.47.0" in out
    assert "ngrok version 3.19.0 (config valid)" in out
    assert ".codegraph/codegraph.db" in out

    assert len(recorded) == 3
    expected_flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    )
    for _, kwargs in recorded:
        assert kwargs["shell"] is False
        assert kwargs["timeout"] == 5
        assert kwargs["creationflags"] == expected_flags


def test_doctor_missing_git_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys):
    _mock_all_tools(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: None if name == "git" else f"/usr/bin/{name}",
    )

    rc = doctor.main([])
    out = capsys.readouterr().out

    assert rc == 1
    assert "❌ git:" in out
    assert "winget install Git.Git" in out
    assert "Missing required dependencies. Fix the ❌ items above." in out


def test_doctor_missing_ngrok_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys):
    _mock_all_tools(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: None if name == "ngrok" else f"/usr/bin/{name}",
    )

    rc = doctor.main([])
    out = capsys.readouterr().out

    assert rc == 1
    assert "❌ ngrok:" in out
    assert "brew install ngrok/ngrok/ngrok" in out
    assert "ngrok config add-authtoken <TOKEN>" in out
    assert "Missing required dependencies. Fix the ❌ items above." in out


@pytest.mark.parametrize(
    ("cfg_rc", "cfg_out", "cfg_err"),
    [
        (
            1,
            "authtoken=2FakeSecretTokenValueDoNotLeak12345",
            "ERROR: invalid authtoken=2FakeSecretTokenValueDoNotLeak12345",
        ),
        (
            1,
            "",
            "ERROR: config file missing secret_token_999",
        ),
        (
            0,
            "Warning: missing authtoken secret_token_999",
            "",
        ),
    ],
)
def test_doctor_ngrok_config_failure_does_not_leak_tokens(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys,
    cfg_rc: int,
    cfg_out: str,
    cfg_err: str,
):
    _mock_all_tools(
        monkeypatch,
        tmp_path,
        ngrok_cfg_rc=cfg_rc,
        ngrok_cfg_out=cfg_out,
        ngrok_cfg_err=cfg_err,
    )

    rc = doctor.main([])
    captured = capsys.readouterr()

    assert rc == 1
    assert "❌ ngrok:" in captured.out
    assert "ngrok config add-authtoken <TOKEN>" in captured.out
    assert "2FakeSecretTokenValueDoNotLeak12345" not in captured.out
    assert "secret_token_999" not in captured.out
    assert "2FakeSecretTokenValueDoNotLeak12345" not in captured.err
    assert "secret_token_999" not in captured.err


def test_doctor_missing_optional_tools_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
):
    _mock_all_tools(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"git", "ngrok"} else None,
    )
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)

    rc = doctor.main([])
    out = capsys.readouterr().out

    assert rc == 0
    assert "All required dependencies are ready." in out
    assert "❌" not in out
    assert out.count("⚪") == 4
    assert "LiveRepoMCP falls back to Python text search" in out
    assert 'mode="ast"' in out
    assert "callers, callees, impact" in out
    assert doctor.CODEGRAPH_RELEASE_URL in out
    assert "live-repo-desktop" in out
    assert "python3-tk" in out


def test_doctor_codegraph_index_detection_in_git_repo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _mock_all_tools(monkeypatch, tmp_path)

    repo = tmp_path / "sample-repo"
    sub = repo / "src" / "pkg"
    sub.mkdir(parents=True)
    (repo / ".git").mkdir()

    res_unindexed = doctor.check_codegraph(cwd=sub)
    assert res_unindexed.ok is True
    assert res_unindexed.required is False
    assert "not indexed yet" in res_unindexed.detail
    assert res_unindexed.hint is not None
    assert "codegraph init" in res_unindexed.hint

    (repo / ".codegraph").mkdir()
    (repo / ".codegraph" / "codegraph.db").write_bytes(b"db")

    res_indexed = doctor.check_codegraph(cwd=sub)
    assert res_indexed.ok is True
    assert "index found" in res_indexed.detail
    assert res_indexed.hint is None

    non_repo = tmp_path / "plain-dir"
    non_repo.mkdir()
    res_outside = doctor.check_codegraph(cwd=non_repo)
    assert res_outside.ok is True
    assert "not a Git repository" in res_outside.detail
    assert res_outside.hint is None


@pytest.mark.parametrize(
    ("platform_name", "expected_snippets"),
    [
        (
            "win32",
            [
                "winget install Git.Git",
                "winget install ngrok.ngrok",
                "winget install BurntSushi.ripgrep.MSVC",
                "winget install ast-grep.ast-grep",
                "standard Python installer",
            ],
        ),
        (
            "darwin",
            [
                "brew install git",
                "brew install ngrok/ngrok/ngrok",
                "brew install ripgrep",
                "brew install ast-grep",
                "standard Python installer",
            ],
        ),
        (
            "linux",
            [
                "sudo apt install git",
                "https://ngrok.com/download",
                "sudo apt install ripgrep",
                "ast-grep",
                "python3-tk",
            ],
        ),
    ],
)
def test_doctor_os_specific_install_hints(
    monkeypatch: pytest.MonkeyPatch,
    platform_name: str,
    expected_snippets: list[str],
):
    monkeypatch.setattr(sys, "platform", platform_name)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)

    results = doctor.run_checks()
    report = doctor.format_report(results)

    for snippet in expected_snippets:
        assert snippet in report


def test_doctor_handles_legacy_cp1252_console_encoding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _mock_all_tools(monkeypatch, tmp_path)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: f"C:\\tools\\{name}.exe" if name in {"git", "ngrok"} else None,
    )
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)

    raw_buf = io.BytesIO()
    cp1252_stream = io.TextIOWrapper(raw_buf, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", cp1252_stream)

    rc = doctor.main([])
    cp1252_stream.flush()
    text = raw_buf.getvalue().decode("cp1252")

    assert rc == 0
    assert "[OK]" in text
    assert "[OPT]" in text
    assert "✅" not in text


def test_doctor_subprocess_timeout_handled(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")

    def raise_timeout(cmd: list[str], **kwargs: object):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    monkeypatch.setattr(os, "name", "posix")

    git_res = doctor.check_git()
    ngrok_res = doctor.check_ngrok()
    assert git_res.ok is False
    assert ngrok_res.ok is False


def test_cli_doctor_help_and_unknown_subcommand(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
):
    _mock_all_tools(monkeypatch, tmp_path)
    import live_repo_mcp

    for attr in ("web_cli", "desktop_ui", "app"):
        monkeypatch.delitem(sys.modules, f"live_repo_mcp.{attr}", raising=False)
        monkeypatch.delattr(live_repo_mcp, attr, raising=False)

    assert cli.main(["doctor"]) == 0
    doctor_out = capsys.readouterr().out
    assert "All required dependencies are ready." in doctor_out
    # Lazy-import guarantee: doctor must not import heavy/GUI subcommands
    assert "live_repo_mcp.web_cli" not in sys.modules
    assert "live_repo_mcp.desktop_ui" not in sys.modules
    assert "live_repo_mcp.app" not in sys.modules

    assert cli.main(["--help"]) == 0
    help_out = capsys.readouterr().out
    assert "usage: live-repo <command>" in help_out
    for cmd_name in ("doctor", "web", "desktop", "server"):
        assert cmd_name in help_out

    assert cli.main(["-h"]) == 0
    assert "doctor" in capsys.readouterr().out

    assert cli.main([]) == 0
    assert "doctor" in capsys.readouterr().out

    assert cli.main(["does-not-exist"]) == 2
    assert "Unknown command" in capsys.readouterr().err


def test_cli_dispatches_web_desktop_server(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, object]] = []

    fake_web = SimpleNamespace(
        main=lambda argv: calls.append(("web", list(argv))) or 0
    )
    fake_desktop = SimpleNamespace(
        main=lambda: calls.append(("desktop", None))
    )
    fake_app = SimpleNamespace(
        main=lambda argv: calls.append(("server", list(argv)))
    )

    import live_repo_mcp

    monkeypatch.setitem(sys.modules, "live_repo_mcp.web_cli", fake_web)
    monkeypatch.setitem(sys.modules, "live_repo_mcp.desktop_ui", fake_desktop)
    monkeypatch.setitem(sys.modules, "live_repo_mcp.app", fake_app)
    monkeypatch.setattr(live_repo_mcp, "web_cli", fake_web, raising=False)
    monkeypatch.setattr(live_repo_mcp, "desktop_ui", fake_desktop, raising=False)
    monkeypatch.setattr(live_repo_mcp, "app", fake_app, raising=False)

    assert cli.main(["web", "--repo", ".", "--domain", "x.ngrok.app"]) == 0
    assert cli.main(["desktop"]) == 0
    assert cli.main(["server", "--transport", "stdio"]) == 0

    assert calls == [
        ("web", ["--repo", ".", "--domain", "x.ngrok.app"]),
        ("desktop", None),
        ("server", ["--transport", "stdio"]),
    ]


def test_doctor_cli_flags_and_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
):
    _mock_all_tools(monkeypatch, tmp_path)

    assert doctor.main(["--help"]) == 0
    assert "usage: live-repo doctor" in capsys.readouterr().out

    unindexed = tmp_path / "other-repo"
    (unindexed / ".git").mkdir(parents=True)
    assert doctor.main(["--cwd", str(unindexed)]) == 0
    out = capsys.readouterr().out
    assert "not indexed yet" in out
    assert "codegraph init" in out


def test_cli_desktop_missing_tkinter_and_system_exit(
    monkeypatch: pytest.MonkeyPatch, capsys
):
    assert cli.main(["desktop", "--help"]) == 0
    assert "usage: live-repo desktop" in capsys.readouterr().out

    assert cli.main(["desktop", "--extra"]) == 2
    assert "unrecognized arguments" in capsys.readouterr().err

    import live_repo_mcp

    monkeypatch.delitem(sys.modules, "live_repo_mcp.desktop_ui", raising=False)
    monkeypatch.delattr(live_repo_mcp, "desktop_ui", raising=False)
    monkeypatch.setitem(sys.modules, "tkinter", None)
    assert cli.main(["desktop"]) == 1
    assert "tkinter is not available" in capsys.readouterr().err

    def raise_exit(_argv):
        raise SystemExit(2)

    fake_exit_web = SimpleNamespace(main=raise_exit)
    monkeypatch.setitem(sys.modules, "live_repo_mcp.web_cli", fake_exit_web)
    monkeypatch.setattr(live_repo_mcp, "web_cli", fake_exit_web, raising=False)
    assert cli.main(["web", "--bad"]) == 2

