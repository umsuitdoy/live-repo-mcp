"""Tier 2 Investigation Tool: investigate_codebase (TASK-18)."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from live_repo_mcp.core.path_guard import resolve_project_file, resolve_read_path
from live_repo_mcp.core.registry import get_project, resolve_project_root
from live_repo_mcp.inspectors.ast_outline import (
    extract_directory_outline,
    format_outlines_text,
)
from live_repo_mcp.inspectors.codegraph import trace_calls, trace_impact
from live_repo_mcp.inspectors.git_cli import get_tree_state
from live_repo_mcp.inspectors.search_cli import run_ast_grep, run_ripgrep
from live_repo_mcp.inspectors.symbol_jedi import find_symbol
from live_repo_mcp.schemas import (
    ImpactDepth,
    InvestigateInput,
    InvestigationMode,
    ProjectConfig,
)

__all__ = ["investigate_codebase", "register_investigate_tool"]


def _normalize_match_file(raw_file: str, root: Path, target_path: Path) -> str | None:
    """Return a project-relative POSIX path if the match points to a file inside the project."""
    cand = Path(raw_file)
    if not cand.is_absolute():
        cand = (target_path / cand) if target_path.is_dir() else (target_path.parent / cand)
    resolved = resolve_project_file(root, cand)
    return resolved.relative_to(root).as_posix() if resolved is not None else None


def _normalize_matches(
    matches: list[dict], root: Path, target_path: Path
) -> list[dict]:
    normalized = []
    for match in matches:
        file = match.get("file", "")
        if file:
            file = _normalize_match_file(file, root, target_path)
            if file is None:
                continue
        normalized.append({**match, "file": file})
    return normalized


def investigate_codebase(
    project_id: str,
    mode: InvestigationMode,
    query: str = "",
    subpath: str | None = None,
    max_results: int = 30,
    config_path: Path | None = None,
    *,
    depth: int | None = None,
    projects: Mapping[str, ProjectConfig] | None = None,
) -> dict[str, Any]:
    """Investigate code structure, symbol references, and call relationships in a repository."""
    req = InvestigateInput(
        project_id=project_id,
        mode=mode,
        query=query,
        subpath=subpath,
        max_results=max_results,
        depth=depth,
    )

    proj = get_project(req.project_id, config_path=config_path, projects=projects)
    root = resolve_project_root(proj, config_path=config_path, frozen=projects is not None)
    target_path = resolve_read_path(root, req.subpath) if req.subpath else root
    tree_state = get_tree_state(root)

    if req.mode == "impact":
        return {
            "project_id": proj.project_id, "mode": req.mode, "tree_state": tree_state.model_dump(),
            **trace_impact(root, req.query.strip(), target_path if req.subpath else None,
                           req.max_results, req.depth if req.depth is not None else 2),
        }

    if req.mode in ("callers", "callees"):
        return {
            "project_id": proj.project_id,
            "mode": req.mode,
            "tree_state": tree_state.model_dump(),
            **trace_calls(
                root, req.mode, req.query.strip(),
                definition_file=target_path if req.subpath else None,
                max_results=req.max_results,
            ),
        }

    if req.mode == "outline":
        outlines, files_truncated = extract_directory_outline(
            root, subpath=req.subpath, max_results=req.max_results
        )
        outline_text, text_truncated = format_outlines_text(outlines)
        return {
            "project_id": proj.project_id,
            "mode": "outline",
            "tree_state": tree_state.model_dump(),
            "outline": outline_text,
            "truncated": files_truncated or text_truncated,
        }

    if req.mode == "symbol":
        clean_query = req.query.strip()
        if not clean_query:
            raise ValueError("query is required when mode='symbol' (e.g. function or class name)")
        res = find_symbol(
            root, symbol_name=clean_query, subpath=req.subpath, max_results=req.max_results
        )
        return {
            "project_id": proj.project_id,
            "mode": "symbol",
            "tree_state": tree_state.model_dump(),
            "symbol": res["symbol"],
            "definition": res["definition"],
            "references": res["references"],
            "truncated": res["truncated"],
        }

    if req.mode == "grep":
        if not req.query or not req.query.strip():
            raise ValueError("query is required when mode='grep'")
        matches, is_truncated = run_ripgrep(
            target_path, query=req.query, max_results=req.max_results
        )
        return {
            "project_id": proj.project_id,
            "mode": "grep",
            "tree_state": tree_state.model_dump(),
            "matches": _normalize_matches(matches, root, target_path),
            "truncated": is_truncated,
        }

    if req.mode == "ast":
        if not req.query or not req.query.strip():
            raise ValueError("query is required when mode='ast' (structural AST pattern)")
        matches, is_truncated = run_ast_grep(
            target_path, pattern=req.query, language=proj.language, max_results=req.max_results
        )
        return {
            "project_id": proj.project_id,
            "mode": "ast",
            "tree_state": tree_state.model_dump(),
            "matches": _normalize_matches(matches, root, target_path),
            "truncated": is_truncated,
        }

    raise ValueError(f"Unsupported mode: {req.mode!r}")


def register_investigate_tool(
    mcp: FastMCP,
    config_path: Path | None = None,
    *,
    projects: Mapping[str, ProjectConfig] | None = None,
) -> None:
    """Register the 'investigate_codebase' tool on a FastMCP instance."""

    @mcp.tool(
        name="investigate_codebase",
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        description=(
            "Tier 2 investigation: 'outline' (compact Python class/function signatures), "
            "'symbol' (Jedi defs/refs), 'grep' (regex search), 'ast' (ast-grep), "
            "'callers'/'callees'/'impact' (CodeGraph index; pass symbol in query, optional subpath "
            "for defining file; impact depth 1–5, default 2)."
        ),
    )
    def investigate_codebase_tool(
        project_id: str,
        mode: InvestigationMode,
        query: str = "",
        subpath: str | None = None,
        max_results: int = 30,
        depth: ImpactDepth | None = None,
    ) -> dict[str, Any]:
        return investigate_codebase(
            project_id=project_id,
            mode=mode,
            query=query,
            subpath=subpath,
            max_results=max_results,
            config_path=config_path,
            projects=projects,
            depth=depth,
        )
