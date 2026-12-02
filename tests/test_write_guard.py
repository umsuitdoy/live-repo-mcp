"""Unit and security invariant tests for WriteGuard and WriteGate."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from live_repo_mcp.core.write_guard import (
    MAX_BATCH_BYTES,
    MAX_EDITS_PER_BATCH,
    MAX_FILE_BYTES,
    WriteGate,
    resolve_write_path,
)


def test_write_guard_constants() -> None:
    assert MAX_FILE_BYTES == 256 * 1024
    assert MAX_BATCH_BYTES == 1024 * 1024
    assert MAX_EDITS_PER_BATCH == 15


def test_resolve_write_path_valid_relative_paths(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "src").mkdir()

    target1, norm1 = resolve_write_path(root, "src/app.py")
    assert target1 == (root / "src" / "app.py").resolve()
    assert norm1 == "src/app.py"

    target2, norm2 = resolve_write_path(root, "src\\nested\\new_mod.py")
    assert target2 == (root / "src" / "nested" / "new_mod.py").resolve()
    assert norm2 == "src/nested/new_mod.py"

    target3, norm3 = resolve_write_path(root, "./README.md")
    assert target3 == (root / "README.md").resolve()
    assert norm3 == "README.md"

    for allowed in (".env.example", ".env.sample", ".ENV.EXAMPLE", ".gitignore", ".github/ci.yml"):
        _, norm = resolve_write_path(root, allowed)
        assert norm == allowed


@pytest.mark.parametrize(
    ("bad_path", "exc_type"),
    [
        ("", ValueError),
        ("   ", ValueError),
        ("src/", ValueError),
        ("src/app\x00.py", PermissionError),
        (".", PermissionError),
        ("./.", PermissionError),
        ("../outside.py", PermissionError),
        ("src/../../outside.py", PermissionError),
        ("src/../inside.py", PermissionError),
        ("..\\outside.py", PermissionError),
        ("/etc/passwd", PermissionError),
        ("\\Windows\\System32\\cmd.exe", PermissionError),
        ("\\\\server\\share\\file.py", PermissionError),
        ("C:relative.py", PermissionError),
        ("C:/abs.py", PermissionError),
        ("D:\\abs.py", PermissionError),
    ],
)
def test_resolve_write_path_rejects_invalid_and_traversal_paths(
    tmp_path: Path, bad_path: str, exc_type: type[Exception]
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    with pytest.raises(exc_type):
        resolve_write_path(root, bad_path)


def test_resolve_write_path_rejects_absolute_inside_root(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    with pytest.raises(PermissionError):
        resolve_write_path(root, str(root / "file.py"))


@pytest.mark.parametrize(
    "blocked_path",
    [
        ".git",
        ".git/config",
        ".git/hooks/pre-commit",
        "packages/sub/.git/HEAD",
        ".GIT/config",
        ".env",
        ".ENV",
        "config/.env",
        ".env.local",
        ".env.production",
        ".env.example.local",
        ".env.",
        "certs/server.pem",
        "keys/TLS.KEY",
        "auth/cert.p12",
        "auth/bundle.pfx",
        "ssh/id_rsa",
        "ssh/id_rsa.pub",
        "ssh/ID_RSA.bak",
        "id_ed25519",
        "ssh/id_ed25519.pub",
    ],
)
def test_resolve_write_path_blocks_protected_denylist(tmp_path: Path, blocked_path: str) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    with pytest.raises(PermissionError):
        resolve_write_path(root, blocked_path)


def test_resolve_write_path_blocks_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (root / "real.py").write_text("x = 1\n", encoding="utf-8")

    try:
        (root / "outside_file.txt").symlink_to(outside / "secret.txt")
        (root / "outside_dir").symlink_to(outside, target_is_directory=True)
        (root / "internal_link.py").symlink_to(root / "real.py")
        (root / "broken_link.py").symlink_to(outside / "missing.py")
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable: {exc}")

    for path in (
        "outside_file.txt",
        "outside_dir/new_file.txt",
        "internal_link.py",
        "broken_link.py",
    ):
        with pytest.raises(PermissionError):
            resolve_write_path(root, path)


def test_resolve_write_path_blocks_simulated_symlink_and_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    sub = root / "sub"
    sub.mkdir()
    outside_target = tmp_path / "outside.py"
    outside_target.write_text("x = 1\n", encoding="utf-8")

    # 1. Simulated symlink on parent segment
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if self == sub.resolve() else orig_is_symlink(self),
    )
    with pytest.raises(PermissionError, match="Symlinks and junctions"):
        resolve_write_path(root, "sub/file.py")

    # 2. Simulated resolved path escaping root without is_symlink=True
    monkeypatch.undo()
    orig_resolve = Path.resolve
    sub_resolved = sub.resolve()
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda self, strict=False: outside_target.resolve()
        if self == sub_resolved
        else orig_resolve(self, strict=strict),
    )
    with pytest.raises(PermissionError, match="escapes project root"):
        resolve_write_path(root, "sub/file.py")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory junction")
def test_resolve_write_path_blocks_windows_junction(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    junction = root / "linked_dir"

    res = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True,
        check=False,
        timeout=5,
    )
    if res.returncode != 0:
        pytest.skip("Directory junction creation unavailable")

    with pytest.raises(PermissionError):
        resolve_write_path(root, "linked_dir/payload.txt")


def test_write_gate_memory_mode() -> None:
    gate = WriteGate()
    assert gate.is_enabled() is False
    gate.set_enabled(True)
    assert gate.is_enabled() is True
    gate.set_enabled(False)
    assert gate.is_enabled() is False

    enabled_gate = WriteGate(default_enabled=True)
    assert enabled_gate.is_enabled() is True


def test_write_gate_file_mode_fail_closed_and_atomic(tmp_path: Path) -> None:
    gate_file = tmp_path / "nested" / "write_gate.json"
    gate = WriteGate(gate_file, default_enabled=True)

    # Missing file must fail closed even if default_enabled=True
    assert gate.is_enabled() is False

    # Persists atomically and is visible to another instance
    gate.set_enabled(True)
    assert gate_file.is_file()
    reader_gate = WriteGate(gate_file)
    assert reader_gate.is_enabled() is True

    gate.set_enabled(False)
    assert reader_gate.is_enabled() is False

    # Invalid / non-strict JSON values must fail closed
    for raw in ("{bad json", "[]", '{"enabled": 1}', '{"enabled": "true"}', '{"enabled": null}'):
        gate_file.write_text(raw, encoding="utf-8")
        assert reader_gate.is_enabled() is False

    # Failed atomic replace leaves existing file intact and removes .tmp files
    gate.set_enabled(True)
    original = gate_file.read_bytes()
    with (
        patch("live_repo_mcp.core.write_guard.os.replace", side_effect=OSError("disk error")),
        pytest.raises(OSError),
    ):
        gate.set_enabled(False)
    assert gate_file.read_bytes() == original
    assert list(gate_file.parent.glob("*.tmp")) == []
    if os.name != "nt":
        assert (gate_file.parent.stat().st_mode & 0o777) == 0o700
