"""AST Outline Inspector: Extract symbols, signatures and docstrings from Python files."""

import ast
from pathlib import Path

from live_repo_mcp.core.path_guard import resolve_project_file, resolve_read_path
from live_repo_mcp.core.truncator import (
    truncate_list,
    truncate_snippet,
    truncate_text_lines,
)

OUTLINE_MAX_DOC_CHARS = 120
OUTLINE_MAX_BYTES = 12288
OUTLINE_MAX_LINES = 500

__all__ = [
    "extract_directory_outline",
    "extract_file_outline",
    "format_outlines_text",
]


def _format_func(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict:
    """Extract function/method metadata: name, parameters, line range, and first docstring line."""
    args: list[str] = [a.arg for a in getattr(node.args, "posonlyargs", [])]
    args.extend(a.arg for a in node.args.args)
    if hasattr(node.args, "kwonlyargs"):
        for a in node.args.kwonlyargs:
            if a.arg not in args:
                args.append(a.arg)

    doc_raw = ast.get_docstring(node) or ""
    doc_lines = [line.strip() for line in doc_raw.splitlines() if line.strip()]

    return {
        "kind": "function",
        "name": node.name,
        "args": args,
        "lines": [node.lineno, getattr(node, "end_lineno", node.lineno)],
        "doc": doc_lines[0] if doc_lines else "",
    }


def extract_file_outline(py_file: Path, rel_path: str) -> dict:
    """Extract class/function signatures and first docstring lines from a Python file."""
    normalized_rel = rel_path.replace("\\", "/")
    if not py_file.is_file():
        return {
            "file": normalized_rel,
            "symbols": [],
            "error": f"File not found: {py_file}",
        }

    try:
        source = py_file.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=normalized_rel)
    except (SyntaxError, OSError, UnicodeDecodeError) as exc:
        return {
            "file": normalized_rel,
            "symbols": [],
            "error": str(exc),
        }

    items: list[dict] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            items.append(_format_func(node))
        elif isinstance(node, ast.ClassDef):
            methods = [
                _format_func(sub)
                for sub in node.body
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            doc_raw = ast.get_docstring(node) or ""
            doc_lines = [line.strip() for line in doc_raw.splitlines() if line.strip()]
            items.append(
                {
                    "kind": "class",
                    "name": node.name,
                    "lines": [node.lineno, getattr(node, "end_lineno", node.lineno)],
                    "doc": doc_lines[0] if doc_lines else "",
                    "methods": methods,
                }
            )

    return {
        "file": normalized_rel,
        "symbols": items,
        "error": None,
    }


def extract_directory_outline(
    project_root: Path | str,
    subpath: str | None = None,
    max_results: int = 30,
) -> tuple[list[dict], bool]:
    """Scan Python files under subpath (or project_root) and extract their outlines."""
    root = Path(project_root).resolve(strict=True)
    target_path = resolve_read_path(root, subpath)

    if target_path.is_file():
        rel_path = target_path.relative_to(root).as_posix()
        return [extract_file_outline(target_path, rel_path)], False

    py_files: list[tuple[Path, str]] = []
    for p in sorted(target_path.rglob("*.py")):
        try:
            rel = p.relative_to(target_path)
        except ValueError:
            continue
        if any(
            part.startswith(".") or part in ("__pycache__", "venv")
            for part in rel.parts
        ):
            continue
        resolved = resolve_project_file(root, p)
        if resolved is not None:
            py_files.append((resolved, p.relative_to(root).as_posix()))

    selected_files, is_truncated = truncate_list(py_files, max_count=max_results)
    outlines = [
        extract_file_outline(file, rel_path) for file, rel_path in selected_files
    ]
    return outlines, is_truncated


def _format_doc_suffix(doc: str) -> str:
    clipped = truncate_snippet(doc, max_chars=OUTLINE_MAX_DOC_CHARS, max_lines=1)
    return f" # {clipped}" if clipped else ""


def format_outlines_text(
    outlines: list[dict],
    *,
    max_bytes: int = OUTLINE_MAX_BYTES,
    max_lines: int = OUTLINE_MAX_LINES,
) -> tuple[str, bool]:
    """Render structured file outlines into compact, LLM-friendly text preserving self/cls."""
    lines: list[str] = []
    single_file = len(outlines) == 1

    for item in outlines:
        file_path = item.get("file", "")
        error = item.get("error")
        symbols = item.get("symbols") or []

        if error:
            lines.append(f"{file_path}: ERROR: {error}")
            continue
        if not symbols:
            if single_file:
                lines.append(f"{file_path}: (no symbols)")
            continue

        lines.append(file_path)
        for sym in symbols:
            kind = sym.get("kind")
            name = sym.get("name", "")
            span = sym.get("lines") or [0, 0]
            doc_suffix = _format_doc_suffix(sym.get("doc") or "")

            if kind == "function":
                args = ", ".join(sym.get("args") or [])
                lines.append(f"  def {name}({args}) [{span[0]}-{span[1]}]{doc_suffix}")
            elif kind == "class":
                lines.append(f"  class {name} [{span[0]}-{span[1]}]{doc_suffix}")
                for method in sym.get("methods") or []:
                    m_name = method.get("name", "")
                    m_args = ", ".join(method.get("args") or [])
                    m_span = method.get("lines") or [0, 0]
                    m_doc = _format_doc_suffix(method.get("doc") or "")
                    lines.append(f"    def {m_name}({m_args}) [{m_span[0]}-{m_span[1]}]{m_doc}")

    return truncate_text_lines("\n".join(lines), max_lines=max_lines, max_bytes=max_bytes)
