# LiveRepoMCP — Project Architecture & Technical Overview

**LiveRepoMCP** (`live-repo-mcp`) is a Python-based **Code Intelligence & Guarded Editing MCP Server** built on FastMCP. It exposes a single local Git repository at a time to web MCP clients (such as Claude, ChatGPT, or Gemini Custom Apps) over an OAuth 2.1-protected ngrok tunnel—read-only by default, with opt-in atomic multi-file editing gated by live controls and strict filesystem guardrails.

---

## Core Architecture (`src/live_repo_mcp/`)

| Layer | Key Modules | Responsibility |
| :--- | :--- | :--- |
| **Auth & Tunnel** (`auth/`, `tunnel.py`) | `oauth_provider.py`, `tunnel.py` | OAuth 2.1 authorization server (`LiveRepoOAuthProvider`, PKCE `S256`, Bearer tokens, `/oauth/consent` Owner Passcode, `/register`, `/revoke`, strict `redirect_uri` allowlisting, SHA-256 hashed persisted state) and loopback-only ASGI routing + ngrok Traffic Policy path allowlist. |
| **MCP Tools** (`tools/`) | `overview_tool.py`, `investigate_tool.py`, `evidence_tool.py`, `edit_tool.py` | Exposes the 4 session MCP tools: `get_project_overview`, `investigate_codebase`, `inspect_evidence`, and opt-in `apply_edits` (plus local `ping` in `create_app()`). |
| **Inspectors** (`inspectors/`) | `ast_outline.py`, `symbol_jedi.py`, `search_cli.py`, `codegraph.py`, `codegraph_bridge.cjs`, `file_reader.py`, `git_cli.py` | Backends for compact AST outlines, Jedi symbol lookup, lexical/structural search (`ripgrep` with Python fallback; `ast-grep`), read-only CodeGraph call/impact analysis, SHA-256 verified file excerpts, and Git `tree_state` / diffs. |
| **Core & Guardrails** (`core/`, `schemas.py`) | `path_guard.py`, `write_guard.py`, `registry.py`, `truncator.py`, `schemas.py` | Symlink-safe read containment (`resolve_read_path`), fail-closed write path guard (`resolve_write_path`) + live `WriteGate`, single-repo session registry, payload truncation, and Pydantic v2 contracts. |
| **Writers** (`writers/`) | `patch_engine.py` | In-memory batch validation, `.py` AST and `.json` syntax checking, `expected_worktree_fingerprint` conflict checks, CRLF preservation, `fsync` + atomic replacement, and unified diff output. |
| **CLI, Desktop & Launchers** | `cli.py`, `doctor.py`, `app.py`, `web_cli.py`, `_clipboard.py`, `desktop_ui.py`, `desktop_runtime.py`, `desktop_config.py`, `_desktop_processes.py`, `launchers/` | Runs `live-repo-mcp` / `live-repo` (`live-repo doctor` diagnostics & subcommand dispatch), cross-platform interactive `live-repo-web` CLI with live slash commands, Tkinter `live-repo-desktop` GUI, process/tunnel supervision, and OS-native desktop launchers (`launchers/start_live_repo.vbs`, `start_live_repo.command`, `start_live_repo.sh`). |

---

## MCP Tools (4 Session Tools + Local `ping`)

| Tool | Access | Default State | Primary Role |
| :--- | :--- | :--- | :--- |
| **`get_project_overview`** | Read-only | Always enabled | Lists active/registered projects or returns up to 200 files, `tree_state`, entry doc previews (up to 40 lines / 4 KB), and `.live-repo-mcp/adr/*.md` summaries. |
| **`investigate_codebase`** | Read-only | Always enabled | Searches and analyzes code across 7 modes (`outline`, `symbol`, `grep`, `ast`, `callers`, `callees`, `impact`) with `max_results` (1–50) and `depth` (1–5 for `impact`). |
| **`inspect_evidence`** | Read-only | Always enabled | Extracts exact `file_lines`, `symbol` bodies, or `git_diff` blocks with SHA-256 content hashes (`content_sha256`), `tree_state`, and 8 KB item / 24 KB batch byte budgets. |
| **`apply_edits`** | Guarded Write | Locked (`WriteGate` OFF) | Atomically applies up to 15 `replace` (unique exact-match `old_text`) or `create` edits per batch behind `WriteGate` and `write_guard`. |
| **`ping`** | Read-only | Local `create_app()` only | Health check returning `{"status": "ok", "system": "LiveRepoMCP"}` (omitted from scoped OAuth sessions). |

---

## Security & Write Guardrails

- **OAuth 2.1 + Clean `/mcp` Endpoint:** No secrets appear in URLs. Every `/mcp` request requires a valid OAuth 2.1 Bearer token. Authorization enforces PKCE (`S256`), interactive `/oauth/consent` Owner Passcode approval (rate-limited after failed attempts), and strict `redirect_uri` allowlisting. Persisted tokens/clients are stored as SHA-256 hashes in `oauth-state.json`, and sanitized diagnostics are written to `%LOCALAPPDATA%\LiveRepoMCP\oauth.log` (Windows) or `~/.local/share/LiveRepoMCP/oauth.log` (macOS/Linux).
- **Double Route Allowlist:** Both the ngrok Traffic Policy (`req.url.raw_path`) and the loopback ASGI `_AllowedPaths` wrapper return `404` for any path outside `/mcp` and the canonical OAuth/discovery routes (`/.well-known/oauth-*`, `/.well-known/openid-configuration`, `/authorize`, `/oauth/consent`, `/token`, `/register`, `/revoke`).
- **Write Gate (`WriteGate`):** Both `live-repo-desktop` and interactive `live-repo-web` register `apply_edits` behind `WriteGate` with `hot_toggle=True` (OFF by default, fail-closed, persisted once enabled) so write permission can be toggled live without restarting the tunnel.
- **Write Guard (`write_guard.py`):** Blocks `..` path traversal, absolute/drive paths, symlinks and Windows directory junctions anywhere along the target path, `.git/`, `.env*` (except `.env.example` and `.env.sample`), and key/certificate files (`*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, `id_ed25519*`). Enforces **256 KB max per file**, **1 MB max per batch**, and **15 edits max per batch**.

---

## CLI, Desktop UI & Cross-Platform Launchers

- **Global Installation:** `uv tool install live-repo-mcp` (or `uv tool install git+https://github.com/umsuitdoy/live-repo-mcp` before PyPI release / for latest `main`, plus one-shot `uvx live-repo-mcp doctor`) exposes `live-repo-mcp`, `live-repo`, `live-repo-web`, `live-repo-desktop`, and `live-repo-server` across any Git repository on Windows, macOS, and Linux.
- **`live-repo` / `live-repo-mcp`:** Unified CLI dispatcher supporting `doctor`, `web`, `desktop`, and `server` subcommands; `live-repo doctor` verifies required tools (`git`, `ngrok`) and optional integrations (`rg`, `sg`, `codegraph`, `tkinter`).
- **`live-repo-web` (Terminal CLI):**
  - Smart defaults for `--repo` (current Git repository root or last saved repo) and `--domain` (saved ngrok domain or interactive prompt).
  - TTY interactive session mode with live slash commands (`/help`, `/status`, `/write [on|off]`, `/show`, `/copy <url|id|secret|pass>` with aliases `/curl`, `/cid`, `/csec`, `/cpass`, plus `/pass [value]`, `/rotate`, `/repo <path>`, `/stop`/`/quit`).
  - Non-TTY / pipe mode printing the clean MCP URL to stdout and credentials/status to stderr while waiting for `Ctrl+C` / `SIGTERM`.
- **`live-repo-desktop` & `launchers/`:**
  - Cross-platform Tkinter launcher UI with live `Allow Write (apply_edits)` Hot Toggle, always-available Copy buttons, masked OAuth credential display, and `Rotate OAuth`.
  - Native desktop launchers in `launchers/` (`start_live_repo.vbs` for Windows, `start_live_repo.command` for macOS, `start_live_repo.sh` for Linux) that resolve the repository root, check `uv`, auto-sync `.venv` against `uv.lock` and `pyproject.toml` via `.venv/.live-repo-ready`, and launch `uv run --no-sync live-repo-desktop`.
- **`live-repo-server`:** Direct FastMCP server entrypoint (`stdio`, `streamable-http`, `sse`, `http`, or scoped `--session-config` loopback OAuth mode).

---

## Tech Stack, Packaging & Verification

- **Runtime & Packaging:** Python `>=3.11`, managed with `uv` and built with `hatchling` (`pyproject.toml`, package `live-repo-mcp`, `src/live_repo_mcp/`).
- **CI & PyPI Publishing:** Automated verification, distribution build, and PyPI Trusted Publisher release via [`.github/workflows/publish.yml`](.github/workflows/publish.yml).
- **Core Dependencies:** `fastmcp`, `pydantic`, `pyyaml`, `python-frontmatter`, `jedi`.
- **Automated Verification:** Comprehensive `pytest` suite (`uv run --extra dev pytest -q`) under `tests/` covering OAuth 2.1 security & token persistence, path/write guardrails, atomic patch engine, all inspectors & tools, `live-repo doctor`, interactive `live-repo-web` CLI, Tkinter desktop UI/runtime, and cross-platform launchers (`tests/test_launchers.py`).
