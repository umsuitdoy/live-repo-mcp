"""Write Tool: apply_edits (atomic multi-file edits with WriteGate)."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from live_repo_mcp.core.registry import get_project, resolve_project_root
from live_repo_mcp.core.write_guard import MAX_EDITS_PER_BATCH, WriteGate
from live_repo_mcp.schemas import ApplyEditsInput, FileEdit, ProjectConfig
from live_repo_mcp.writers.patch_engine import apply_edits_batch

__all__ = ["apply_edits", "register_edit_tool"]


def apply_edits(
    project_id: str,
    edits: Sequence[FileEdit | dict[str, Any]],
    expected_worktree_fingerprint: str | None = None,
    config_path: Path | None = None,
    *,
    projects: Mapping[str, ProjectConfig] | None = None,
    write_gate: WriteGate | None = None,
) -> dict[str, Any]:
    """Validate gate & inputs, then atomically apply a batch of file edits."""
    if write_gate is not None and not write_gate.is_enabled():
        raise PermissionError(
            "Write mode is currently OFF (locked). Enable 'Allow Write' in LiveRepoMCP Desktop, run '/write on' in live-repo-web, or start with --allow-write."
        )

    req = ApplyEditsInput(
        project_id=project_id,
        edits=list(edits),
        expected_worktree_fingerprint=expected_worktree_fingerprint,
    )
    proj = get_project(req.project_id, config_path=config_path, projects=projects)
    root = resolve_project_root(proj, config_path=config_path, frozen=projects is not None)
    output = apply_edits_batch(
        project_root=root,
        project_id=proj.project_id,
        edits=req.edits,
        expected_worktree_fingerprint=req.expected_worktree_fingerprint,
    )
    return output.model_dump()


def register_edit_tool(
    mcp: FastMCP,
    config_path: Path | None = None,
    *,
    projects: Mapping[str, ProjectConfig] | None = None,
    write_gate: WriteGate | None = None,
) -> None:
    """Register the 'apply_edits' tool on a FastMCP instance."""

    @mcp.tool(
        name="apply_edits",
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        description=(
            "Atomically apply multi-file 'replace' (unique exact old_text) or 'create' edits. "
            "Checks .py/.json syntax before writing, supports expected_worktree_fingerprint, "
            "and returns unified diffs for modified files with tree_state."
        ),
    )
    def apply_edits_tool(
        project_id: str,
        edits: Annotated[list[FileEdit], Field(min_length=1, max_length=MAX_EDITS_PER_BATCH)],
        expected_worktree_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        return apply_edits(
            project_id=project_id,
            edits=edits,
            expected_worktree_fingerprint=expected_worktree_fingerprint,
            config_path=config_path,
            projects=projects,
            write_gate=write_gate,
        )
