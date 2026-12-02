"""Core module: path guarding, configuration registry, and truncator."""

from live_repo_mcp.core.path_guard import resolve_read_path
from live_repo_mcp.core.registry import (
    find_default_config_path,
    get_project,
    load_projects_config,
)
from live_repo_mcp.core.truncator import (
    truncate_items_by_bytes,
    truncate_list,
    truncate_snippet,
    truncate_text_lines,
)

__all__ = [
    "find_default_config_path",
    "get_project",
    "load_projects_config",
    "resolve_read_path",
    "truncate_items_by_bytes",
    "truncate_list",
    "truncate_snippet",
    "truncate_text_lines",
]
