"""Tier 3 Evidence Tool: inspect_evidence (TASK-19)."""

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from live_repo_mcp.core.path_guard import resolve_read_path
from live_repo_mcp.core.registry import get_project, resolve_project_root
from live_repo_mcp.core.truncator import truncate_text_lines
from live_repo_mcp.inspectors.file_reader import read_file_lines, read_symbol_content
from live_repo_mcp.inspectors.git_cli import get_git_diff, get_tree_state
from live_repo_mcp.schemas import (
    EvidenceItem,
    EvidenceTarget,
    InspectEvidenceOutput,
    ProjectConfig,
)

__all__ = ["inspect_evidence", "register_evidence_tool"]

MAX_ITEM_BYTES = 8192
MAX_BATCH_EVIDENCE_BYTES = 24576
MIN_ITEM_BUDGET_BYTES = 256


def _process_target(
    root: Path,
    target: EvidenceTarget | dict[str, Any],
    *,
    max_bytes: int = MAX_ITEM_BYTES,
) -> EvidenceItem:
    """Process a single evidence extraction target (file_lines, symbol, or git_diff)."""
    t = target if isinstance(target, EvidenceTarget) else EvidenceTarget(**target)
    norm_path = t.path.replace("\\", "/")

    # Guard against path traversal for every target
    resolve_read_path(root, norm_path, allow_missing=True)

    if max_bytes < MIN_ITEM_BUDGET_BYTES:
        return EvidenceItem(
            kind=t.kind,
            path=norm_path,
            line_range=None,
            content_sha256=None,
            content=(
                f"[... Truncated: batch byte budget ({MAX_BATCH_EVIDENCE_BYTES} bytes) "
                "exhausted; inspect this target separately ...]"
            ),
            truncated=True,
        )

    if t.kind == "file_lines":
        return read_file_lines(
            root,
            rel_path=norm_path,
            start_line=t.start_line,
            end_line=t.end_line,
            max_bytes=max_bytes,
        )

    if t.kind == "symbol":
        if not t.symbol_name or not t.symbol_name.strip():
            raise ValueError(f"symbol_name is required when kind='symbol' for path {t.path!r}")
        return read_symbol_content(
            root,
            rel_path=norm_path,
            symbol_name=t.symbol_name.strip(),
            max_bytes=max_bytes,
        )

    if t.kind == "git_diff":
        raw_diff = get_git_diff(
            root,
            rel_path=norm_path,
            base_ref=t.base_ref,
            target_ref=t.target_ref,
        )
        sha256_hex = hashlib.sha256(raw_diff.encode("utf-8")).hexdigest()
        content, is_truncated = truncate_text_lines(raw_diff, max_lines=200, max_bytes=max_bytes)
        return EvidenceItem(
            kind="git_diff",
            path=norm_path,
            line_range=None,
            content_sha256=sha256_hex,
            content=content,
            truncated=is_truncated,
        )

    raise ValueError(f"Unsupported evidence kind: {t.kind!r}")


def inspect_evidence(
    project_id: str,
    targets: list[EvidenceTarget | dict[str, Any]],
    config_path: Path | None = None,
    *,
    projects: Mapping[str, ProjectConfig] | None = None,
) -> dict[str, Any]:
    """Extract exact technical evidence (Tier 3) with SHA-256 hashes and working tree state."""
    if not targets:
        raise ValueError("targets list must not be empty")

    proj = get_project(project_id, config_path=config_path, projects=projects)
    root = resolve_project_root(proj, config_path=config_path, frozen=projects is not None)
    tree_state = get_tree_state(root)

    items: list[EvidenceItem] = []
    remaining_bytes = MAX_BATCH_EVIDENCE_BYTES
    for target in targets:
        budget = min(MAX_ITEM_BYTES, remaining_bytes)
        item = _process_target(root, target, max_bytes=budget)
        items.append(item)
        if remaining_bytes >= MIN_ITEM_BUDGET_BYTES:
            remaining_bytes = max(0, remaining_bytes - len(item.content.encode("utf-8")))

    output = InspectEvidenceOutput(
        project_id=proj.project_id,
        tree_state=tree_state,
        evidence_items=items,
    )
    return output.model_dump()


def register_evidence_tool(
    mcp: FastMCP,
    config_path: Path | None = None,
    *,
    projects: Mapping[str, ProjectConfig] | None = None,
) -> None:
    """Register the 'inspect_evidence' tool on a FastMCP instance."""

    @mcp.tool(
        name="inspect_evidence",
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        description=(
            "Tier 3 evidence with SHA-256 hashes and tree_state: "
            "'file_lines' (line ranges), 'symbol' (source body), or 'git_diff'."
        ),
    )
    def inspect_evidence_tool(
        project_id: str,
        targets: list[EvidenceTarget],
    ) -> dict[str, Any]:
        return inspect_evidence(
            project_id=project_id, targets=targets, config_path=config_path, projects=projects
        )
