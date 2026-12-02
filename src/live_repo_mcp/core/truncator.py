"""Payload truncation for LiveRepoMCP LLM context protection."""

import json

__all__ = [
    "truncate_items_by_bytes",
    "truncate_list",
    "truncate_snippet",
    "truncate_text_lines",
]


def truncate_text_lines(
    text: str,
    max_lines: int = 200,
    max_bytes: int = 8192,
) -> tuple[str, bool]:
    """
    Truncate text if it exceeds line count or UTF-8 byte limits.

    Args:
        text: Input text string.
        max_lines: Maximum number of lines (default 200).
        max_bytes: Maximum byte size (default 8192 - 8KB).

    Returns:
        Tuple of (truncated_text, was_truncated).
        When truncated, appends a notice line:
        '\\n[... Truncated: showing X of Y lines / bytes ...]'
    """
    lines = text.splitlines()
    total_lines = len(lines)
    text_bytes = text.encode("utf-8")
    total_bytes = len(text_bytes)

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return text, False

    kept_lines: list[str] = []
    current_bytes = 0

    for i, line in enumerate(lines):
        if i >= max_lines:
            break
        line_bytes = line.encode("utf-8")
        extra = 1 if kept_lines else 0
        if current_bytes + len(line_bytes) + extra > max_bytes:
            if not kept_lines:
                trimmed = line_bytes[:max_bytes].decode("utf-8", errors="ignore")
                kept_lines.append(trimmed)
            break
        kept_lines.append(line)
        current_bytes += len(line_bytes) + extra

    trimmed_text = "\n".join(kept_lines)
    shown_lines = len(kept_lines)
    shown_bytes = len(trimmed_text.encode("utf-8"))

    if total_lines > max_lines and total_bytes > max_bytes:
        notice = f"\n[... Truncated: showing {shown_lines} of {total_lines} lines / {shown_bytes} of {total_bytes} bytes ...]"
    elif total_lines > max_lines:
        notice = f"\n[... Truncated: showing {shown_lines} of {total_lines} lines ...]"
    else:
        notice = f"\n[... Truncated: showing {shown_bytes} of {total_bytes} bytes ...]"

    return trimmed_text + notice, True


def truncate_list(items: list, max_count: int = 50) -> tuple[list, bool]:
    """
    Truncate a list if it exceeds max_count (default 50 items).

    Returns:
        Tuple of (truncated_list, was_truncated).
    """
    if not isinstance(items, list):
        items = list(items)
    if len(items) <= max_count:
        return items, False
    return items[:max_count], True


def truncate_snippet(
    text: str,
    *,
    max_chars: int = 200,
    max_lines: int = 1,
    strip: bool = True,
) -> str:
    """Truncate a code snippet or docstring to bounded lines and characters."""
    cleaned = text.strip() if strip else text.rstrip("\r\n")
    if not cleaned:
        return ""

    lines = cleaned.splitlines()
    clipped = len(lines) > max_lines
    if clipped:
        lines = lines[:max_lines]
    result = "\n".join(lines)

    if len(result) > max_chars:
        if max_chars <= 3:
            return result[:max_chars]
        return result[: max_chars - 3].rstrip() + "..."
    if clipped:
        if max_chars <= 3:
            return result[:max_chars]
        if len(result) + 3 <= max_chars:
            return result + "..."
        return result[: max_chars - 3].rstrip() + "..."
    return result


def truncate_items_by_bytes(
    items: list[dict],
    *,
    max_bytes: int = 8192,
) -> tuple[list[dict], bool]:
    """Keep leading dict items whose compact JSON fits within max_bytes (at least 1 item)."""
    if not items:
        return [], False

    kept: list[dict] = []
    used_bytes = 2  # JSON array brackets '[]'
    for item in items:
        item_bytes = len(
            json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        extra = 1 if kept else 0
        if kept and used_bytes + extra + item_bytes > max_bytes:
            return kept, True
        kept.append(item)
        used_bytes += extra + item_bytes
    return kept, False
