"""Atomic multi-file patch engine with syntax validation and CRLF preservation."""

import ast
import difflib
import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal

from live_repo_mcp.core.truncator import truncate_text_lines
from live_repo_mcp.core.write_guard import (
    MAX_BATCH_BYTES,
    MAX_EDITS_PER_BATCH,
    MAX_FILE_BYTES,
    resolve_write_path,
)
from live_repo_mcp.inspectors.git_cli import get_tree_state
from live_repo_mcp.schemas import AppliedFileResult, ApplyEditsOutput, FileEdit

__all__ = ["apply_edits_batch"]


@dataclass
class _StagedFile:
    norm_path: str
    target_path: Path
    original_text: str | None
    current_text: str
    line_ending: Literal["\n", "\r\n"]
    action: Literal["modified", "created"]
    replacements: int = 0


def _render_bytes(lf_text: str, line_ending: Literal["\n", "\r\n"]) -> bytes:
    rendered = lf_text.replace("\n", "\r\n") if line_ending == "\r\n" else lf_text
    return rendered.encode("utf-8")


def _assert_file_size(norm_path: str, byte_len: int) -> None:
    if byte_len > MAX_FILE_BYTES:
        raise ValueError(
            f"File {norm_path!r} exceeds maximum allowed size ({byte_len} > {MAX_FILE_BYTES} bytes)."
        )


def _assert_existing_parents_are_dirs(root: Path, target_path: Path, norm_path: str) -> None:
    for parent in target_path.parents:
        if parent == root:
            break
        if parent.exists() and not parent.is_dir():
            raise NotADirectoryError(
                f"Cannot create {norm_path!r}: parent {parent.name!r} is a file."
            )


def _read_text_file(target_path: Path, norm_path: str) -> tuple[str, Literal["\n", "\r\n"]]:
    if not target_path.exists() or not target_path.is_file():
        raise FileNotFoundError(f"Target file does not exist: {norm_path!r}")
    _assert_file_size(norm_path, target_path.stat().st_size)

    raw_bytes = target_path.read_bytes()
    _assert_file_size(norm_path, len(raw_bytes))
    if b"\x00" in raw_bytes:
        raise ValueError(f"Cannot edit binary file: {norm_path!r}")

    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"File {norm_path!r} is not valid UTF-8: {exc}") from exc

    line_ending: Literal["\n", "\r\n"] = "\r\n" if "\r\n" in raw_text else "\n"
    return raw_text.replace("\r\n", "\n"), line_ending


def _check_syntax(norm_path: str, lf_text: str) -> None:
    suffix = Path(norm_path).suffix.lower()
    if suffix == ".py":
        try:
            ast.parse(lf_text, filename=norm_path)
        except SyntaxError as exc:
            raise ValueError(
                f"Python syntax error in {norm_path} line {exc.lineno}: {exc.msg}"
            ) from exc
    elif suffix == ".json":
        try:
            json.loads(lf_text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"JSON syntax error in {norm_path} line {exc.lineno}: {exc.msg}"
            ) from exc


def _atomic_write_bytes(target_path: Path, payload: bytes) -> None:
    temp_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb", dir=target_path.parent, suffix=".tmp", delete=False
        ) as f:
            temp_path = Path(f.name)
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, target_path)
    except BaseException:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        raise


def _stage_edits(root: Path, parsed_edits: list[FileEdit]) -> dict[str, _StagedFile]:
    staged: dict[str, _StagedFile] = {}
    for edit in parsed_edits:
        target_path, norm_path = resolve_write_path(root, edit.path)
        if "\x00" in edit.new_text:
            raise ValueError(f"Null bytes are not allowed in file text for {norm_path!r}.")

        key = norm_path.lower() if os.name == "nt" else norm_path

        if edit.kind == "create":
            if key in staged or target_path.exists():
                raise FileExistsError(f"Cannot create {norm_path!r}: file already exists.")
            _assert_existing_parents_are_dirs(root, target_path, norm_path)
            line_ending: Literal["\n", "\r\n"] = "\r\n" if "\r\n" in edit.new_text else "\n"
            lf_text = edit.new_text.replace("\r\n", "\n")
            _assert_file_size(norm_path, len(_render_bytes(lf_text, line_ending)))
            staged[key] = _StagedFile(
                norm_path=norm_path,
                target_path=target_path,
                original_text=None,
                current_text=lf_text,
                line_ending=line_ending,
                action="created",
                replacements=0,
            )
            continue

        entry = staged.get(key)
        if entry is None:
            lf_text, line_ending = _read_text_file(target_path, norm_path)
            entry = _StagedFile(
                norm_path=norm_path,
                target_path=target_path,
                original_text=lf_text,
                current_text=lf_text,
                line_ending=line_ending,
                action="modified",
                replacements=0,
            )
            staged[key] = entry

        old_lf = (edit.old_text or "").replace("\r\n", "\n")
        new_lf = edit.new_text.replace("\r\n", "\n")
        count = entry.current_text.count(old_lf)
        if count == 0:
            raise ValueError(
                f"old_text not found in {norm_path!r}. Call inspect_evidence to read the latest content first."
            )
        if count > 1:
            raise ValueError(
                f"old_text matched {count} locations in {norm_path!r}. "
                "Provide more surrounding context so it matches uniquely."
            )

        updated_lf = entry.current_text.replace(old_lf, new_lf, 1)
        _assert_file_size(norm_path, len(_render_bytes(updated_lf, entry.line_ending)))
        entry.current_text = updated_lf
        entry.replacements += 1

    return staged


def _build_unified_diff(staged_files: Sequence[_StagedFile]) -> tuple[str, bool]:
    chunks: list[str] = []
    for entry in staged_files:
        if entry.action == "created":
            continue
        before = [] if entry.original_text is None else entry.original_text.splitlines()
        after = entry.current_text.splitlines()
        fromfile = f"a/{entry.norm_path}"
        tofile = f"b/{entry.norm_path}"
        lines = list(
            difflib.unified_diff(before, after, fromfile=fromfile, tofile=tofile, lineterm="")
        )
        if lines:
            chunks.append("\n".join(lines))
    return truncate_text_lines("\n".join(chunks), max_lines=200, max_bytes=8192)


def apply_edits_batch(
    project_root: Path | str,
    project_id: str,
    edits: Sequence[FileEdit | dict[str, Any]],
    expected_worktree_fingerprint: str | None = None,
) -> ApplyEditsOutput:
    """Validate, syntax-check, and atomically apply a batch of file edits."""
    root = Path(project_root).resolve(strict=True)
    edits_list = list(edits)
    if not edits_list:
        raise ValueError("edits must not be empty.")
    if len(edits_list) > MAX_EDITS_PER_BATCH:
        raise ValueError(
            f"Too many edits in batch ({len(edits_list)} > {MAX_EDITS_PER_BATCH})."
        )

    parsed_edits = [
        e if isinstance(e, FileEdit) else FileEdit.model_validate(e) for e in edits_list
    ]

    if expected_worktree_fingerprint is not None:
        current_state = get_tree_state(root)
        if current_state.worktree_fingerprint != expected_worktree_fingerprint:
            raise ValueError(
                f"Worktree fingerprint mismatch: expected {expected_worktree_fingerprint!r}, "
                f"current {current_state.worktree_fingerprint!r}. Inspect the updated files first."
            )

    staged = _stage_edits(root, parsed_edits)
    staged_list = list(staged.values())

    rendered_payloads: list[tuple[_StagedFile, bytes]] = []
    total_batch_bytes = 0
    for entry in staged_list:
        payload = _render_bytes(entry.current_text, entry.line_ending)
        total_batch_bytes += len(payload)
        if total_batch_bytes > MAX_BATCH_BYTES:
            raise ValueError(
                f"Total staged batch size exceeds maximum allowed ({MAX_BATCH_BYTES} bytes)."
            )
        _check_syntax(entry.norm_path, entry.current_text)
        rendered_payloads.append((entry, payload))

    for entry, payload in rendered_payloads:
        target_path, _ = resolve_write_path(root, entry.norm_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(target_path, payload)

    diff, diff_truncated = _build_unified_diff(staged_list)
    tree_state = get_tree_state(root)
    applied = [
        AppliedFileResult(
            path=entry.norm_path,
            action=entry.action,
            replacements=entry.replacements,
        )
        for entry in staged_list
    ]
    return ApplyEditsOutput(
        project_id=project_id,
        tree_state=tree_state,
        applied=applied,
        diff=diff,
        diff_truncated=diff_truncated,
    )
