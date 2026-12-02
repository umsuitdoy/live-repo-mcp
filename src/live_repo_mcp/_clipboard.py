"""Cross-platform clipboard helper with safe error reporting."""

import os
import subprocess
import sys
from contextlib import suppress

try:
    import tkinter as tk
except ImportError:  # pragma: no cover - headless Python builds without Tk
    tk = None  # type: ignore[assignment]

_CLIPBOARD_TIMEOUT_SECONDS = 5


def _clipboard_commands() -> tuple[list[list[str]], int]:
    if os.name == "nt":
        return [["clip"]], getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if sys.platform == "darwin":
        return [["pbcopy"]], 0
    return [
        ["wl-copy"],
        ["xclip", "-selection", "clipboard"],
        ["xsel", "--clipboard", "--input"],
    ], 0


def _run_clipboard_command(
    command: list[str], text: str, *, creationflags: int
) -> tuple[bool, str | None]:
    try:
        result = subprocess.run(
            command,
            input=text,
            text=True,
            encoding="utf-8",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
            creationflags=creationflags,
            timeout=_CLIPBOARD_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Clipboard command timed out."
    except (OSError, UnicodeError):
        return False, "Clipboard command could not be executed."
    if result.returncode == 0:
        return True, None
    return False, f"Clipboard command exited with status {result.returncode}."


def _copy_via_tkinter(text: str) -> tuple[bool, str | None]:
    if tk is None:
        return False, "Tkinter clipboard fallback is unavailable."
    tcl_error = getattr(tk, "TclError", RuntimeError)
    if not isinstance(tcl_error, type) or not issubclass(tcl_error, BaseException):
        tcl_error = RuntimeError
    root = None
    try:
        root = tk.Tk()
        root.withdraw()
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update()
    except (tcl_error, RuntimeError, OSError):
        return False, "No clipboard utility or GUI display available."
    finally:
        if root is not None:
            with suppress(tcl_error, RuntimeError):
                root.destroy()
    return True, None


def copy_to_clipboard(text: str) -> tuple[bool, str | None]:
    """Copy text to the system clipboard without exposing text in errors."""
    commands, creationflags = _clipboard_commands()
    last_reason: str | None = None
    for command in commands:
        copied, reason = _run_clipboard_command(
            command, text, creationflags=creationflags
        )
        if copied:
            return True, None
        if reason is not None:
            last_reason = reason

    copied, tk_reason = _copy_via_tkinter(text)
    if copied:
        return True, None
    if last_reason == "Clipboard command timed out.":
        return False, last_reason
    return False, tk_reason or last_reason or "No clipboard backend available."
