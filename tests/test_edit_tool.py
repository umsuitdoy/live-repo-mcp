"""Integration and FastMCP Client tests for apply_edits and WriteGate live hot toggle."""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from live_repo_mcp.core.write_guard import WriteGate
from live_repo_mcp.schemas import ProjectConfig
from live_repo_mcp.tools import apply_edits, register_analysis_tools, register_edit_tool


def _init_git_repo(path: Path) -> None:
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, timeout=5)
    subprocess.run(
        ["git", "config", "user.name", "Tester"], cwd=path, check=True, capture_output=True, timeout=5
    )
    subprocess.run(
        ["git", "config", "user.email", "tester@example.com"],
        cwd=path,
        check=True,
        capture_output=True,
        timeout=5,
    )


@pytest.fixture
def edit_env(tmp_path: Path) -> dict[str, Path | dict[str, ProjectConfig]]:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _init_git_repo(repo_dir)

    (repo_dir / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True, timeout=5)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True, timeout=5
    )

    config_file = tmp_path / "projects.yaml"
    config_file.write_text(
        f"""projects:
  demo:
    root_path: "{repo_dir.as_posix()}"
    language: "python"
    entry_docs: []
""",
        encoding="utf-8",
    )
    projects = {"demo": ProjectConfig(project_id="demo", root_path=str(repo_dir))}
    return {"repo_dir": repo_dir, "config_path": config_file, "projects": projects}


def test_apply_edits_direct_and_gate_check(edit_env) -> None:
    cfg = edit_env["config_path"]
    repo = edit_env["repo_dir"]

    locked_gate = WriteGate(default_enabled=False)
    with pytest.raises(PermissionError, match="Write mode is currently OFF"):
        apply_edits(
            project_id="demo",
            edits=[{"kind": "replace", "path": "main.py", "old_text": "VALUE = 1", "new_text": "VALUE = 2"}],
            config_path=cfg,
            write_gate=locked_gate,
        )
    assert (repo / "main.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    res = apply_edits(
        project_id="demo",
        edits=[{"kind": "replace", "path": "main.py", "old_text": "VALUE = 1", "new_text": "VALUE = 2"}],
        config_path=cfg,
        write_gate=None,
    )
    assert res["project_id"] == "demo"
    assert res["applied"] == [{"path": "main.py", "action": "modified", "replacements": 1}]
    assert (repo / "main.py").read_text(encoding="utf-8") == "VALUE = 2\n"


def test_register_edit_tool_metadata_and_analysis_isolation() -> None:
    analysis_only = FastMCP("analysis_only")
    register_analysis_tools(analysis_only)
    assert "tool:apply_edits@" not in analysis_only.local_provider._components

    mcp = FastMCP("with_write")
    register_edit_tool(mcp)
    comp = mcp.local_provider._components["tool:apply_edits@"]
    assert comp.name == "apply_edits"
    assert comp.annotations.read_only_hint is False
    assert comp.annotations.destructive_hint is True
    assert comp.annotations.idempotent_hint is False
    assert comp.annotations.open_world_hint is False

    props = comp.parameters.get("properties", {})
    assert {"project_id", "edits", "expected_worktree_fingerprint"}.issubset(props.keys())
    assert "config_path" not in props
    assert "write_gate" not in props


def test_fastmcp_client_live_hot_toggle(edit_env, tmp_path: Path) -> None:
    repo = edit_env["repo_dir"]
    projects = edit_env["projects"]
    gate_file = tmp_path / "runtime" / "write_gate.json"
    server_gate = WriteGate(gate_file)
    ui_gate = WriteGate(gate_file)

    mcp = FastMCP("hot_toggle_mcp")
    register_analysis_tools(mcp, projects=projects)
    register_edit_tool(mcp, projects=projects, write_gate=server_gate)

    async def _verify() -> None:
        async with asyncio.timeout(10), Client(mcp) as client:
            tools = {t.name for t in await client.list_tools()}
            assert "apply_edits" in tools

            # 1. Initially OFF (missing gate_file fails closed)
            with pytest.raises(ToolError, match="Write mode is currently OFF"):
                await client.call_tool(
                    "apply_edits",
                    {
                        "project_id": "demo",
                        "edits": [
                            {
                                "kind": "replace",
                                "path": "main.py",
                                "old_text": "VALUE = 1",
                                "new_text": "VALUE = 2",
                            }
                        ],
                    },
                )
            assert (repo / "main.py").read_text(encoding="utf-8") == "VALUE = 1\n"

            # 2. Hot-toggle ON via separate WriteGate instance (simulating LiveRepoMCP Desktop UI)
            ui_gate.set_enabled(True)
            overview = await client.call_tool("get_project_overview", {"project_id": "demo"})
            fp = overview.data["tree_state"]["worktree_fingerprint"]

            edit_res = await client.call_tool(
                "apply_edits",
                {
                    "project_id": "demo",
                    "expected_worktree_fingerprint": fp,
                    "edits": [
                        {
                            "kind": "replace",
                            "path": "main.py",
                            "old_text": "VALUE = 1",
                            "new_text": "VALUE = 2",
                        },
                        {"kind": "create", "path": "extra.json", "new_text": '{"ok": true}\n'},
                    ],
                },
            )
            assert edit_res.data["applied"] == [
                {"path": "main.py", "action": "modified", "replacements": 1},
                {"path": "extra.json", "action": "created", "replacements": 0},
            ]
            assert (repo / "main.py").read_text(encoding="utf-8") == "VALUE = 2\n"
            assert json.loads((repo / "extra.json").read_text(encoding="utf-8")) == {"ok": True}

            # 3. Stale fingerprint rejected while ON
            with pytest.raises(ToolError, match="Worktree fingerprint mismatch"):
                await client.call_tool(
                    "apply_edits",
                    {
                        "project_id": "demo",
                        "expected_worktree_fingerprint": fp,
                        "edits": [{"kind": "create", "path": "nope.py", "new_text": "x = 1\n"}],
                    },
                )
            assert not (repo / "nope.py").exists()

            # 4. Hot-toggle OFF immediately blocks subsequent write calls
            ui_gate.set_enabled(False)
            with pytest.raises(ToolError, match="Write mode is currently OFF"):
                await client.call_tool(
                    "apply_edits",
                    {
                        "project_id": "demo",
                        "edits": [{"kind": "create", "path": "blocked.py", "new_text": "x = 1\n"}],
                    },
                )
            assert not (repo / "blocked.py").exists()

            # 5. Malformed gate file fails closed
            gate_file.write_text("{corrupt", encoding="utf-8")
            with pytest.raises(ToolError, match="Write mode is currently OFF"):
                await client.call_tool(
                    "apply_edits",
                    {
                        "project_id": "demo",
                        "edits": [{"kind": "create", "path": "blocked2.py", "new_text": "x = 1\n"}],
                    },
                )

    asyncio.run(_verify())
