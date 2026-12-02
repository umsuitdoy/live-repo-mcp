#!/usr/bin/env bash
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd -P)"
cd "$REPO_ROOT"

show_error() {
    local msg="$1"
    printf 'Error: %s\n' "$msg" >&2
    if command -v zenity >/dev/null 2>&1 && zenity --error --title="LiveRepoMCP Desktop" --text="$msg" >/dev/null 2>&1; then
        return 0
    fi
    if command -v kdialog >/dev/null 2>&1 && kdialog --error "$msg" --title "LiveRepoMCP Desktop" >/dev/null 2>&1; then
        return 0
    fi
    if command -v notify-send >/dev/null 2>&1; then
        notify-send -u critical "LiveRepoMCP Desktop" "$msg" >/dev/null 2>&1 || true
    fi
}

if ! command -v uv >/dev/null 2>&1; then
    show_error "uv is required to run LiveRepoMCP Desktop. Install it from: https://docs.astral.sh/uv/getting-started/installation/"
    exit 1
fi

MARKER="$REPO_ROOT/.venv/.live-repo-ready"
LOCKFILE="$REPO_ROOT/uv.lock"
PYPROJECT="$REPO_ROOT/pyproject.toml"
DESKTOP_BIN="$REPO_ROOT/.venv/bin/live-repo-desktop"

needs_sync=0
if [[ ! -f "$MARKER" || ! -x "$DESKTOP_BIN" ]]; then
    needs_sync=1
elif [[ ! -f "$LOCKFILE" || ! -f "$PYPROJECT" ]]; then
    needs_sync=1
elif [[ "$LOCKFILE" -nt "$MARKER" || "$PYPROJECT" -nt "$MARKER" ]]; then
    needs_sync=1
fi

if [[ "$needs_sync" -eq 1 ]]; then
    printf 'LiveRepoMCP Setup: syncing dependencies...\n'
    if ! uv sync; then
        show_error "LiveRepoMCP setup failed. Run 'uv sync' in a terminal for details."
        exit 1
    fi
    mkdir -p "$REPO_ROOT/.venv"
    if ! touch "$MARKER"; then
        show_error "Could not save setup status. Please try again."
        exit 1
    fi
fi

if ! uv run --no-sync live-repo-desktop; then
    show_error "LiveRepoMCP Desktop could not start. Run 'uv run live-repo-desktop' in a terminal for details."
    exit 1
fi
