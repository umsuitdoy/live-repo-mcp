"""Write-mode path guard and live write gate for LiveRepoMCP Core Security."""

import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import NamedTemporaryFile

__all__ = [
    "MAX_BATCH_BYTES",
    "MAX_EDITS_PER_BATCH",
    "MAX_FILE_BYTES",
    "WriteGate",
    "resolve_write_path",
]

MAX_FILE_BYTES = 256 * 1024
MAX_BATCH_BYTES = 1024 * 1024
MAX_EDITS_PER_BATCH = 15

_ALLOWED_ENV_NAMES = frozenset({".env.example", ".env.sample"})
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_SECRET_KEY_BASENAMES = frozenset({"id_rsa", "id_ed25519"})


def _normalize_write_segments(rel_path: str) -> tuple[list[str], str]:
    """Validate relative path syntax and split into clean POSIX segments."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError("Write path must not be empty.")
    if "\x00" in rel_path:
        raise PermissionError("Write path must not contain null bytes.")

    norm = rel_path.replace("\\", "/")
    has_drive = len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha()
    if (
        norm.startswith("/")
        or has_drive
        or Path(rel_path).is_absolute()
        or PurePosixPath(norm).is_absolute()
        or PureWindowsPath(rel_path).is_absolute()
        or PureWindowsPath(rel_path).drive != ""
    ):
        raise PermissionError(f"Absolute or drive-prefixed paths are not allowed: {rel_path!r}")

    raw_parts = norm.split("/")
    if ".." in raw_parts:
        raise PermissionError(f"Path traversal ('..') is not allowed: {rel_path!r}")

    segments = [part for part in raw_parts if part and part != "."]
    if not segments:
        raise PermissionError(f"Path must resolve strictly inside project root: {rel_path!r}")
    if norm.endswith("/"):
        raise ValueError(f"Write path must specify a file, not a directory: {rel_path!r}")

    return segments, "/".join(segments)


def _assert_not_protected(segments: list[str], norm_rel: str) -> None:
    """Enforce hardcoded protected denylist (case-insensitive)."""
    lower_segments = [seg.lower() for seg in segments]
    if any(seg == ".git" or seg.rstrip(" .") == ".git" for seg in lower_segments):
        raise PermissionError(f"Writing to protected Git path is blocked: {norm_rel!r}")

    raw_name = lower_segments[-1]
    stripped_name = raw_name.rstrip(" .")

    for name in (raw_name, stripped_name):
        if name == ".env" or (name.startswith(".env.") and raw_name not in _ALLOWED_ENV_NAMES):
            raise PermissionError(
                f"Writing to protected environment file is blocked: {norm_rel!r}"
            )
        if (
            name.endswith(_SECRET_SUFFIXES)
            or name in _SECRET_KEY_BASENAMES
            or any(name.startswith(f"{prefix}.") for prefix in _SECRET_KEY_BASENAMES)
        ):
            raise PermissionError(
                f"Writing to protected secret/key file is blocked: {norm_rel!r}"
            )


def _is_reparse_point(path: Path) -> bool:
    """Return True if path is a symlink or a Windows directory junction."""
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def resolve_write_path(project_root: Path | str, rel_path: str) -> tuple[Path, str]:
    """Validate and resolve a project-relative write path without crossing symlinks or denylist."""
    root = Path(project_root).resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(f"Project root is not a directory: {root}")

    segments, norm_rel = _normalize_write_segments(rel_path)
    _assert_not_protected(segments, norm_rel)

    current = root
    for seg in segments:
        current = current / seg
        if _is_reparse_point(current):
            raise PermissionError(
                f"Symlinks and junctions are not allowed in write paths: {rel_path!r}"
            )
        if current.exists():
            resolved_current = current.resolve(strict=True)
            if resolved_current != root and root not in resolved_current.parents:
                raise PermissionError(f"Path escapes project root: {rel_path!r}")

    target_path = (root / norm_rel).resolve(strict=False)
    if target_path == root or root not in target_path.parents:
        raise PermissionError(f"Path escapes project root: {rel_path!r}")

    return target_path, norm_rel


class WriteGate:
    """Live write-mode toggle backed by memory or an atomic JSON flag file."""

    def __init__(self, gate_file: Path | None = None, *, default_enabled: bool = False) -> None:
        self.gate_file: Path | None = Path(gate_file) if gate_file is not None else None
        self._enabled: bool = bool(default_enabled)

    def is_enabled(self) -> bool:
        """Return True only when write mode is explicitly enabled (fail-closed)."""
        if self.gate_file is None:
            return self._enabled
        try:
            data = json.loads(self.gate_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return isinstance(data, dict) and data.get("enabled") is True

    def set_enabled(self, enabled: bool) -> None:
        """Update write mode status and persist atomically when gate_file is set."""
        enabled_bool = bool(enabled)
        self._enabled = enabled_bool
        if self.gate_file is None:
            return

        self.gate_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.gate_file.parent,
                suffix=".tmp",
                delete=False,
            ) as f:
                temp_path = Path(f.name)
                json.dump({"enabled": enabled_bool}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, self.gate_file)
        except BaseException:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
            raise
