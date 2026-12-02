# RMR

[![M8ven Verified](https://m8ven.ai/badge/mcp/umsuitdoy-rmr-eesvjs?v=004315c8add9b5d87216a7d8e6f27331&variant=verified)](https://m8ven.ai/mcp/umsuitdoy-rmr-eesvjs?s=readme)

GitHub connectors and file uploads only show web AI static snapshots—missing uncommitted edits and code relationships. RMR gives web models live local code intelligence (read-only by default, with optional guarded atomic edits) over your local Git repository via MCP + OAuth 2.1:

- **Smart search:** Query AST patterns (`ast-grep`) and text (`ripgrep`).
- **Deep context:** Resolve symbols, callers, and change impact with CodeGraph.
- **Live state:** Pull uncommitted Git diffs and SHA-256 verified excerpts without copy-pasting.
- **Guarded atomic writes (opt-in):** Apply multi-file `replace`/`create` batches via `apply_edits` behind `write_guard`, `.py`/`.json` syntax checks, and a live Hot Toggle (OFF by default; preserved once enabled).

## Updates

Highlights since `v1.0.0`:

- **OAuth 2.1 authentication & clean `/mcp` endpoint:** Replaced the secret-in-URL (`/mcp/<key>`) scheme with OAuth 2.1 (PKCE `S256` + Bearer tokens), interactive `/oauth/consent` approval via a local **Owner Passcode**, Dynamic Client Registration (`/register`) plus pre-registered credentials, strict Google `redirect_uri` allowlisting, and ngrok Traffic Policy route filtering.
- **Opt-in guarded atomic writes (`apply_edits`):** Added a single atomic write tool supporting up to 15 `replace` (unique exact-match `old_text`) or `create` edits per batch, with in-memory validation, `.py`/`.json` syntax checking, `write_guard` path/secret protection, optional `expected_worktree_fingerprint` checks, and compact unified diffs. Existing read-only tool schemas remain unchanged.
- **Live Hot Toggle & persistent write mode:** Added `--allow-write` / `--read-only` / `--rotate-auth` / `--redirect-uri` on `rmr-web`, and a live **Allow Write (`apply_edits`)** toggle on RMR Desktop (OFF by default; remembered once turned ON) that switches write access without restarting the tunnel.
- **RMR Desktop UX & diagnostics:** Added always-enabled **Copy** buttons next to `MCP URL`, `OAuth Client ID`, `OAuth Client Secret`, and `Owner Passcode` (usable while Online even when secrets are masked), **Show OAuth secrets**, **Rotate OAuth**, and sanitized OAuth diagnostics logged to `%LOCALAPPDATA%\RMR\oauth.log`.

## Quickstart

1. Start a session using **Terminal** or **RMR Desktop** (expand the setup sections below).
2. In Gemini on the web (or another MCP-compatible web client), open **Settings → Connected Apps → Custom apps → Add MCP server** and enter `https://<your-domain>/mcp`.
3. Complete OAuth 2.1 authorization (via Dynamic Client Registration or your pre-registered **OAuth Client ID** and **OAuth Client Secret**), then enter your local **Owner Passcode** at `/oauth/consent` to approve access.

**NOTICE:** Tool results reach your web AI client through ngrok. Choose only repositories you have permission to share through those services.

<details>
<summary><strong>Requirements</strong></summary>

- **Core:** Python 3.11+, Git, and [uv](https://docs.astral.sh/uv/getting-started/installation/).
- **Tunnel:** Install the [ngrok CLI](https://ngrok.com/download) on `PATH`, configure your authtoken, and assign a static domain to your ngrok account. See [ngrok agent setup](https://ngrok.com/docs/start).
- **Windows Desktop launcher (optional):** Python with Tkinter and Windows Script Host (Windows only).
- **Optional search tools:** `ripgrep` (`rg`) accelerates text search (RMR falls back to Python when unavailable). `ast-grep` (`sg`) is required for structural AST pattern search.
- **Optional CodeGraph integration:** The official Windows installation of CodeGraph **1.6.2** is required for call tracing (`callers`, `callees`) and `impact` analysis. See [CodeGraph 1.6.2 release](https://github.com/colbymchenry/codegraph/releases/tag/v1.6.2).

</details>

<details>
<summary><strong>Terminal setup (Windows, macOS, Linux)</strong></summary>

1. Open a terminal in the RMR directory and start a session:

   ```sh
   uv run rmr-web --repo "/path/to/your/repo" --domain your-domain.ngrok-free.app --port 8000
   ```

   *Example:*

   ```sh
   uv run rmr-web --repo "E:/project/rmr_source" --domain abc-xyz-example.ngrok-free.app --port 8000
   ```

2. Copy the clean HTTPS MCP URL printed to stdout (`https://your-domain.ngrok-free.app/mcp`) along with the OAuth 2.1 credentials (`OAuth Client ID`, `OAuth Client Secret`, `Owner Passcode`) and active write mode printed to stderr.
3. Keep the terminal open while using the connector. Press **Ctrl+C** to stop the tunnel and server.
4. Restarting with the last successful repo and domain reuses saved OAuth credentials and write-mode preferences:
   - `--allow-write` — Register and enable `apply_edits` (OFF by default; persisted for future runs until `--read-only` is passed).
   - `--read-only` — Switch back to pure read-only mode (hides `apply_edits` and persists the preference).
   - `--rotate-auth` — Rotate the OAuth client secret and owner passcode and revoke all previously issued tokens.
   - `--redirect-uri <pattern>` *(repeatable)* — Allow additional OAuth callback URIs beyond the built-in Google whitelist (`https://vertexaisearch.cloud.google.com/oauth-redirect`, `https://oauth-redirect.googleusercontent.com/r/*`, `https://*.googleusercontent.com/*`).

</details>

<details>
<summary><strong>RMR Desktop setup (Windows)</strong></summary>

1. Run [start_rmr.vbs](start_rmr.vbs). The launcher installs dependencies when needed and opens RMR Desktop.
2. Select your repository, enter your [ngrok domain](https://dashboard.ngrok.com/domains), and click **Start**.
3. Use the **Copy** buttons next to `MCP URL` (`https://<domain>/mcp`), `OAuth Client ID`, `OAuth Client Secret`, and `Owner Passcode`—all Copy buttons stay enabled while the server is Online (even when secrets are masked).
4. Toggle **Show OAuth secrets** to inspect values, or click **Rotate OAuth** to generate new credentials and revoke existing tokens on the next Start.
5. Use the **Allow Write (`apply_edits`)** Hot Toggle (OFF by default; remembered once turned ON) to lock or unlock writes live without restarting the tunnel or reconnecting your web client.
6. On Windows Desktop, sanitized OAuth diagnostics (without secrets, tokens, or codes) are written to `%LOCALAPPDATA%\RMR\oauth.log` so you can inspect the exact `redirect_uri` used by your client and tighten `allowed_redirect_uris` in settings if desired.

</details>

<details>
<summary><strong>How it works &amp; MCP tools</strong></summary>

```text
Web MCP client (e.g. Gemini)
   │  OAuth 2.1 (PKCE S256 + Bearer)
   ▼
ngrok (Traffic Policy route allowlist)
   │  Streamable HTTP on loopback (/mcp + OAuth routes)
   ▼
FastMCP + RmrOAuthProvider
   ├── Read tools: get_project_overview, investigate_codebase, inspect_evidence
   └── Write tool (opt-in): apply_edits ── WriteGate + write_guard + atomic patch engine
                                              │
                                       selected repository
                                         ├── source files and Git
                                         └── CodeGraph index
```

Each session creates an isolated one-repo registry (project ID `project`). All paths are validated against the selected repository root:

- **Terminal (`rmr-web`):** Pure read-only by default (only the three analysis tools are registered). Passing `--allow-write` registers `apply_edits` and persists that choice until `--read-only` is passed.
- **Desktop (`rmr-desktop`):** Registers `apply_edits` behind `WriteGate` (OFF by default) so you can toggle write permission live without reconnecting.

### Tools

- **`get_project_overview`** — Lists the active repository when called without `project_id`. For a specific project, returns the file listing, previews of entry documents (`README.md`, `AGENTS.md`, `docs/architecture.md` if present), architecture decision records (`.rmr/adr/*.md`), and Git `tree_state`.
- **`investigate_codebase`** — Locates code and relationships by `mode`:
  - `outline` — Lists Python classes and functions using Python's AST.
  - `symbol` — Finds Python definitions and references with Jedi.
  - `grep` — Searches text or regular expressions with ripgrep (or Python fallback).
  - `ast` — Searches structural syntax patterns with ast-grep.
  - `callers` / `callees` — Finds direct incoming or outgoing calls via CodeGraph.
  - `impact` — Follows affected dependents across multiple steps via CodeGraph.
- **`inspect_evidence`** — Returns a line range (`file_lines`), a symbol's source (`symbol`), or a Git diff (`git_diff`). File excerpts include a SHA-256 content hash.
- **`apply_edits`** *(opt-in via `--allow-write` or Desktop Hot Toggle)* — Atomically applies up to 15 edits (`replace` with unique exact-match `old_text`, or `create` for new files) in a single all-or-nothing batch. Validates every edit in memory first (including `.py` AST and `.json` syntax checks), writes via temporary file + `fsync` + atomic replace, supports optional `expected_worktree_fingerprint` conflict checks, and returns the updated `tree_state` plus a compact unified diff.

</details>

<details>
<summary><strong>Security &amp; write guardrails</strong></summary>

- **OAuth 2.1 authentication:** Clean `/mcp` endpoint protected by Bearer tokens (no secret in URLs), PKCE (`S256`), interactive `/oauth/consent` Owner Passcode approval, strict `redirect_uri` allowlist, and SHA-256 hashed persisted token state (`oauth-state.json`).
- **Route allowlist:** Both ngrok Traffic Policy (`req.url.raw_path`) and the ASGI app reject any path outside `/mcp` and the canonical OAuth/discovery routes (`/.well-known/oauth-*`, `/.well-known/openid-configuration`, `/authorize`, `/token`, `/register`, `/revoke`, `/oauth/consent`).
- **Write guard (`write_guard`):** Blocks path traversal (`..`), absolute/drive paths, symlinks and Windows junctions on targets or parent directories, `.git/`, `.env*` (except `.env.example` and `.env.sample`), and private key/certificate files (`*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, `id_ed25519*`).
- **Batch &amp; size caps:** Enforces a maximum of **256 KB per file**, **1 MB total per batch**, and **15 edits per batch**.

</details>

<details>
<summary><strong>CodeGraph integration</strong></summary>

Install the official Windows build of CodeGraph 1.6.2 and run `codegraph init` from the root of the repository you want to analyze. RMR opens that repo's `.codegraph/codegraph.db` in read-only mode. Run `codegraph sync` in the same repo to refresh the index after code changes.

For `callers`, `callees`, and `impact`, pass the symbol name in `query`. Use `subpath` to select the exact definition file when names overlap. If that file has no matching definition, the result is empty. For calls, `line` identifies the definition and `call_line` identifies the call site in the caller's file when the index has it.

For example, after indexing this repository and sharing it in a session, call `investigate_codebase` with these arguments to see which symbols depend on `get_project`:

```json
{
  "project_id": "project",
  "mode": "impact",
  "query": "get_project",
  "subpath": "src/rmr/core/registry.py",
  "depth": 2,
  "max_results": 10
}
```

Impact results group affected symbols by definition and show the shortest dependency path to each. If a group contains overloads, its `definition` is representative and each path starts at the overload it follows. `depth` controls the number of dependency steps (1–5, default 2). `max_results` caps the number of groups and the total number of affected symbols (default 30, maximum 50). `ambiguous` signals multiple matching definition groups, and `truncated` signals that a limit omitted results.

</details>

<details>
<summary><strong>Development &amp; verification</strong></summary>

Run the automated test suite:

```sh
uv run --extra dev pytest -q
```

To manually verify a web session with a sample repository:

- Confirm unauthenticated `POST /mcp` returns `401` and unknown paths return `404`.
- Complete the OAuth 2.1 flow through `/oauth/consent` using the local Owner Passcode.
- Call `get_project_overview`, `investigate_codebase`, and `inspect_evidence` in order and confirm all results stay within the selected repository.
- Confirm `apply_edits` is blocked (or hidden in CLI read-only mode) while write mode is OFF, then enable `Allow Write` (or restart with `--allow-write`) and verify a `create` / `replace` edit succeeds atomically.
- Stop the session and confirm the URL stops serving requests.
- Rotate credentials (`--rotate-auth` or **Rotate OAuth**), restart, and confirm previously issued tokens are rejected until re-authorized.

</details>

## Result

See an example session output in [RMR-Project-Overview.md](RMR-Project-Overview.md).

## License

RMR is released under the [MIT License](LICENSE). Third-party tools (`ngrok`, `ripgrep`, `ast-grep`, and [CodeGraph](https://github.com/colbymchenry/codegraph)) are not bundled with RMR; they are installed separately by the user and governed by their own licenses.
