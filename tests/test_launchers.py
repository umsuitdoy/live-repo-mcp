"""Verification tests for cross-platform desktop launchers under launchers/."""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHERS_DIR = REPO_ROOT / "launchers"
POSIX_LAUNCHERS = ("start_live_repo.command", "start_live_repo.sh")


def test_root_vbs_moved_into_launchers() -> None:
    """Ensure launchers exist under launchers/ and legacy start_rmr.* files are removed."""
    assert not (REPO_ROOT / "start_rmr.vbs").exists()
    assert not (LAUNCHERS_DIR / "start_rmr.vbs").exists()
    assert not (LAUNCHERS_DIR / "start_rmr.command").exists()
    assert not (LAUNCHERS_DIR / "start_rmr.sh").exists()
    assert (LAUNCHERS_DIR / "start_live_repo.vbs").is_file()
    for name in POSIX_LAUNCHERS:
        assert (LAUNCHERS_DIR / name).is_file()


@pytest.mark.parametrize("filename", POSIX_LAUNCHERS)
def test_posix_launcher_line_endings_and_flow(filename: str) -> None:
    """Verify LF line endings, parent repo resolution, uv sync flow, and desktop launch."""
    raw = (LAUNCHERS_DIR / filename).read_bytes()
    assert b"\r\n" not in raw, f"{filename} must use LF line endings only"

    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in text
    assert ".." in text
    assert "https://docs.astral.sh/uv/getting-started/installation/" in text
    assert ".live-repo-ready" in text
    assert "uv.lock" in text
    assert "pyproject.toml" in text
    assert ".venv/bin/live-repo-desktop" in text
    assert "uv sync" in text
    assert "uv run --no-sync live-repo-desktop" in text
    assert "LiveRepoMCP Desktop" in text


def test_macos_launcher_uses_osascript_and_finder_paths() -> None:
    """Verify macOS .command launcher includes Finder PATH entries and osascript dialog."""
    text = (LAUNCHERS_DIR / "start_live_repo.command").read_text(encoding="utf-8")
    assert "$HOME/.local/bin" in text
    assert "/opt/homebrew/bin" in text
    assert "/usr/local/bin" in text
    assert "osascript" in text
    assert "display dialog" in text
    assert "LiveRepoMCP Desktop" in text


def test_linux_launcher_supports_desktop_dialogs() -> None:
    """Verify Linux .sh launcher includes ~/.local/bin and GUI error dialog fallbacks."""
    text = (LAUNCHERS_DIR / "start_live_repo.sh").read_text(encoding="utf-8")
    assert "$HOME/.local/bin" in text
    assert "zenity --error" in text
    assert "kdialog --error" in text
    assert "notify-send" in text
    assert "LiveRepoMCP Desktop" in text


def test_windows_vbs_launcher_navigates_parent_and_syncs() -> None:
    """Verify Windows VBS resolves parent repo root, checks uv, syncs, and launches."""
    text = (LAUNCHERS_DIR / "start_live_repo.vbs").read_text(encoding="utf-8")
    assert text.count("GetParentFolderName") >= 2
    assert "where uv" in text
    assert "https://docs.astral.sh/uv/getting-started/installation/" in text
    assert ".live-repo-ready" in text
    assert "uv.lock" in text
    assert "pyproject.toml" in text
    assert r".venv\Scripts\live-repo-desktop.exe" in text
    assert "uv sync" in text
    assert "uv run --no-sync live-repo-desktop" in text
    assert "LiveRepoMCP Desktop" in text


@pytest.mark.parametrize("filename", POSIX_LAUNCHERS)
def test_posix_launchers_executable_in_git_index(filename: str) -> None:
    """Verify macOS and Linux launchers are staged with 100755 executable mode in Git."""
    if not (REPO_ROOT / ".git").exists() or shutil.which("git") is None:
        pytest.skip("Git repository metadata is unavailable.")

    rel_path = f"launchers/{filename}"
    res = subprocess.run(
        ["git", "ls-files", "--stage", "--", rel_path],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    line = res.stdout.strip()
    assert line, f"{rel_path} must be tracked in the Git index"
    mode = line.split()[0]
    assert mode == "100755", f"Expected Git mode 100755 for {rel_path}, got {mode}"
