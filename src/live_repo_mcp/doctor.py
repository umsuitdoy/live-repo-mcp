"""Environment diagnostics for LiveRepoMCP local dependencies."""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

CODEGRAPH_RELEASE_URL = "https://github.com/colbymchenry/codegraph/releases/tag/v1.6.2"

_MISSING_AUTHTOKEN_MARKERS = (
    "missing authtoken",
    "no authtoken",
    "without authtoken",
    "authtoken missing",
    "authtoken not",
    "authtoken is required",
    "authtoken is not",
    "add-authtoken",
)

_INSTALL_HINTS: dict[str, dict[str, str]] = {
    "git": {
        "win32": "Install with: winget install Git.Git",
        "darwin": "Install with: brew install git",
        "linux": "Install with: sudo apt install git",
    },
    "ngrok": {
        "win32": (
            "Install with: winget install ngrok.ngrok "
            "(then run: ngrok config add-authtoken <TOKEN>)"
        ),
        "darwin": (
            "Install with: brew install ngrok/ngrok/ngrok "
            "(then run: ngrok config add-authtoken <TOKEN>)"
        ),
        "linux": (
            "Install from https://ngrok.com/download "
            "(then run: ngrok config add-authtoken <TOKEN>)"
        ),
    },
    "ripgrep": {
        "win32": "Install with: winget install BurntSushi.ripgrep.MSVC",
        "darwin": "Install with: brew install ripgrep",
        "linux": "Install with: sudo apt install ripgrep",
    },
    "ast-grep": {
        "win32": "Install with: winget install ast-grep.ast-grep",
        "darwin": "Install with: brew install ast-grep",
        "linux": "Install with: cargo install ast-grep (or npm install -g @ast-grep/cli)",
    },
    "codegraph": {
        "win32": f"Install CodeGraph 1.6.2 from {CODEGRAPH_RELEASE_URL}",
        "darwin": (
            "Install CodeGraph 1.6.2 (official Windows build required for call tracing): "
            f"{CODEGRAPH_RELEASE_URL}"
        ),
        "linux": (
            "Install CodeGraph 1.6.2 (official Windows build required for call tracing): "
            f"{CODEGRAPH_RELEASE_URL}"
        ),
    },
    "tkinter": {
        "win32": "Install Python using the standard Python installer with tcl/tk enabled.",
        "darwin": (
            "Install Python using the standard Python installer (python.org) "
            "or run: brew install python-tk"
        ),
        "linux": "Install Tk support: sudo apt install python3-tk",
    },
}


@dataclass(frozen=True)
class CheckResult:
    """Outcome of a single local environment dependency check."""

    name: str
    required: bool
    ok: bool
    detail: str
    hint: str | None = None


def _normalize_platform(platform: str | None = None) -> str:
    plat = (sys.platform if platform is None else platform).lower()
    if plat.startswith("win"):
        return "win32"
    if plat == "darwin":
        return "darwin"
    return "linux"


def _get_hint(tool: str, platform: str | None = None) -> str:
    return _INSTALL_HINTS[tool][_normalize_platform(platform)]


def _run_command(args: list[str]) -> subprocess.CompletedProcess[str] | None:
    """Execute a CLI probe safely with shell=False and timeout=5."""
    creationflags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    )
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=5,
            check=False,
            creationflags=creationflags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _first_line(text: str | None) -> str:
    if not text:
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _find_git_root(cwd: Path) -> Path | None:
    try:
        resolved = cwd.resolve()
    except OSError:
        resolved = cwd
    for candidate in (resolved, *resolved.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _check_ngrok_config(ngrok_bin: str) -> tuple[bool, str, str | None]:
    """Check ngrok config/authtoken safely without ever exposing raw command output."""
    cfg_proc = _run_command([ngrok_bin, "config", "check"])
    auth_hint = "Run: ngrok config add-authtoken <TOKEN>"
    if cfg_proc is None:
        return False, "config check timed out or failed", auth_hint

    combined = f"{cfg_proc.stdout or ''}\n{cfg_proc.stderr or ''}".lower()
    if cfg_proc.returncode != 0:
        if "authtoken" in combined:
            return False, "authtoken missing or not configured", auth_hint
        return False, "config check failed", auth_hint

    if any(marker in combined for marker in _MISSING_AUTHTOKEN_MARKERS):
        return False, "authtoken missing or not configured", auth_hint

    return True, "config valid", None


def check_git(platform: str | None = None) -> CheckResult:
    """Check whether git is available on PATH and responds to --version."""
    hint = _get_hint("git", platform)
    git_bin = shutil.which("git")
    if not git_bin:
        return CheckResult(
            name="git",
            required=True,
            ok=False,
            detail="not found on PATH",
            hint=hint,
        )

    proc = _run_command([git_bin, "--version"])
    if proc is None or proc.returncode != 0:
        return CheckResult(
            name="git",
            required=True,
            ok=False,
            detail="found on PATH, but 'git --version' failed",
            hint=hint,
        )

    version = _first_line(proc.stdout) or "available"
    return CheckResult(name="git", required=True, ok=True, detail=version)


def check_ngrok(platform: str | None = None) -> CheckResult:
    """Check whether ngrok is installed, responds to version, and has valid config."""
    ngrok_bin = shutil.which("ngrok")
    if not ngrok_bin:
        return CheckResult(
            name="ngrok",
            required=True,
            ok=False,
            detail="not found on PATH",
            hint=_get_hint("ngrok", platform),
        )

    ver_proc = _run_command([ngrok_bin, "version"])
    if ver_proc is None or ver_proc.returncode != 0:
        return CheckResult(
            name="ngrok",
            required=True,
            ok=False,
            detail="found on PATH, but 'ngrok version' failed",
            hint=_get_hint("ngrok", platform),
        )

    version = _first_line(ver_proc.stdout) or "ngrok available"
    config_ok, config_status, config_hint = _check_ngrok_config(ngrok_bin)
    return CheckResult(
        name="ngrok",
        required=True,
        ok=config_ok,
        detail=f"{version} ({config_status})",
        hint=config_hint,
    )


def check_ripgrep(platform: str | None = None) -> CheckResult:
    """Check whether optional ripgrep (rg) is available on PATH."""
    rg_bin = shutil.which("rg")
    if not rg_bin:
        return CheckResult(
            name="ripgrep (rg)",
            required=False,
            ok=False,
            detail="not found on PATH (LiveRepoMCP falls back to Python text search)",
            hint=_get_hint("ripgrep", platform),
        )
    return CheckResult(
        name="ripgrep (rg)",
        required=False,
        ok=True,
        detail=f"available ({rg_bin})",
    )


def check_ast_grep(platform: str | None = None) -> CheckResult:
    """Check whether optional ast-grep (sg) is available on PATH."""
    sg_bin = shutil.which("sg")
    if not sg_bin:
        return CheckResult(
            name="ast-grep (sg)",
            required=False,
            ok=False,
            detail='not found on PATH (required only for mode="ast" structural search)',
            hint=_get_hint("ast-grep", platform),
        )
    return CheckResult(
        name="ast-grep (sg)",
        required=False,
        ok=True,
        detail=f"available ({sg_bin})",
    )


def check_codegraph(
    cwd: Path | None = None, platform: str | None = None
) -> CheckResult:
    """Check optional CodeGraph CLI and repository index status if in a Git repo."""
    cg_bin = shutil.which("codegraph")
    if not cg_bin:
        return CheckResult(
            name="codegraph",
            required=False,
            ok=False,
            detail="not found on PATH (required only for callers, callees, impact)",
            hint=_get_hint("codegraph", platform),
        )

    target_cwd = Path.cwd() if cwd is None else cwd
    git_root = _find_git_root(target_cwd)
    if git_root is None:
        return CheckResult(
            name="codegraph",
            required=False,
            ok=True,
            detail=f"available ({cg_bin}); current directory is not a Git repository",
        )

    db_path = git_root / ".codegraph" / "codegraph.db"
    if db_path.is_file():
        return CheckResult(
            name="codegraph",
            required=False,
            ok=True,
            detail=f"available ({cg_bin}); repository index found (.codegraph/codegraph.db)",
        )

    return CheckResult(
        name="codegraph",
        required=False,
        ok=True,
        detail=(
            f"available ({cg_bin}); repository not indexed yet "
            "(.codegraph/codegraph.db missing)"
        ),
        hint="Run: codegraph init",
    )


def check_tkinter(platform: str | None = None) -> CheckResult:
    """Check whether optional tkinter is available for live-repo-desktop GUI."""
    try:
        spec = importlib.util.find_spec("tkinter")
    except (ImportError, ValueError):
        spec = None

    if spec is None:
        return CheckResult(
            name="tkinter",
            required=False,
            ok=False,
            detail="not available (optional — required only for live-repo-desktop GUI)",
            hint=_get_hint("tkinter", platform),
        )
    return CheckResult(
        name="tkinter",
        required=False,
        ok=True,
        detail="available (for live-repo-desktop GUI)",
    )


def run_checks(cwd: Path | str | None = None) -> list[CheckResult]:
    """Run all required and optional LiveRepoMCP environment checks."""
    target_cwd = Path.cwd() if cwd is None else Path(cwd)
    return [
        check_git(),
        check_ngrok(),
        check_ripgrep(),
        check_ast_grep(),
        check_codegraph(cwd=target_cwd),
        check_tkinter(),
    ]


def _badge(result: CheckResult, *, ascii_only: bool) -> str:
    if ascii_only:
        if result.ok:
            return "[OK]"
        return "[FAIL]" if result.required else "[OPT]"
    if result.ok:
        return "✅"
    return "❌" if result.required else "⚪"


def format_report(
    results: Sequence[CheckResult], *, ascii_only: bool = False
) -> str:
    """Format diagnostic results into a grouped, human-readable report."""
    required_items = [item for item in results if item.required]
    optional_items = [item for item in results if not item.required]

    lines: list[str] = ["LiveRepoMCP Environment Check", ""]
    for heading, items in (("Required:", required_items), ("Optional:", optional_items)):
        if not items:
            continue
        lines.append(heading)
        for item in items:
            lines.append(f"  {_badge(item, ascii_only=ascii_only)} {item.name}: {item.detail}")
            if item.hint:
                lines.append(f"     Hint: {item.hint}")
        lines.append("")

    if all(item.ok for item in required_items):
        lines.append("All required dependencies are ready.")
    else:
        fail_badge = "[FAIL]" if ascii_only else "❌"
        lines.append(f"Missing required dependencies. Fix the {fail_badge} items above.")
    return "\n".join(lines)


def _can_encode(text: str, stream: TextIO) -> bool:
    encoding = getattr(stream, "encoding", None)
    if not encoding:
        return True
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def _write_report(
    results: Sequence[CheckResult], stream: TextIO | None = None
) -> None:
    out = sys.stdout if stream is None else stream
    report = format_report(results, ascii_only=not _can_encode("✅ ❌ ⚪", out))
    if not _can_encode(report, out):
        report = format_report(results, ascii_only=True)
    try:
        out.write(report + "\n")
    except UnicodeEncodeError:
        ascii_report = format_report(results, ascii_only=True)
        encoding = getattr(out, "encoding", None) or "ascii"
        safe_text = ascii_report.encode(encoding, errors="replace").decode(
            encoding, errors="replace"
        )
        out.write(safe_text + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    """Check LiveRepoMCP local dependencies, print report, and return exit code."""
    parser = argparse.ArgumentParser(
        prog="live-repo doctor",
        description="Check local dependencies required and optional for LiveRepoMCP.",
    )
    parser.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="Directory to inspect for a Git repository and CodeGraph index",
    )
    arg_list = [] if argv is None else list(argv)
    try:
        args = parser.parse_args(arg_list)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return 1 if exc.code else 0

    results = run_checks(cwd=args.cwd)
    _write_report(results)
    return 0 if all(item.ok for item in results if item.required) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
