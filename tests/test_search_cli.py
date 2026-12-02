"""Unit tests for Safe CLI Search Inspector with Ripgrep & AST-Grep (TASK-10)."""

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from live_repo_mcp.inspectors.search_cli import run_ast_grep, run_ripgrep


class TestSearchCli:
    def test_run_ripgrep_matching(self, tmp_path: Path) -> None:
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        sample = pkg / "service.py"
        sample.write_text(
            "def resolve_read_path(root, rel):\n    return root / rel\n",
            encoding="utf-8",
        )

        matches, is_truncated = run_ripgrep(tmp_path, "resolve_read_path", max_results=5)
        assert is_truncated is False
        assert len(matches) == 1
        item = matches[0]
        assert item["file"] == "pkg/service.py"
        assert "\\" not in item["file"]
        assert item["line"] == 1
        assert "def resolve_read_path" in item["snippet"]

    def test_run_ripgrep_argument_injection_defense(self, tmp_path: Path) -> None:
        sample = tmp_path / "flags.py"
        sample.write_text("# normal code without flags\nx = 1\n", encoding="utf-8")

        captured_cmds: list[list[str]] = []
        orig_run = subprocess.run

        def spy_run(cmd, *args, **kwargs):
            captured_cmds.append(list(cmd))
            assert kwargs.get("shell") is False
            return orig_run(cmd, *args, **kwargs)

        with patch("live_repo_mcp.inspectors.search_cli.subprocess.run", side_effect=spy_run):
            for malicious_query in ["-e", "--pcre2", "-v", "--invalid-flag-attempt"]:
                matches, trunc = run_ripgrep(tmp_path, malicious_query, max_results=5)
                assert matches == []
                assert trunc is False

        assert len(captured_cmds) == 4
        for cmd in captured_cmds:
            assert "--" in cmd
            sep_idx = cmd.index("--")
            # Query and target_path must strictly appear after '--'
            assert sep_idx == len(cmd) - 3

    def test_search_missing_cli_graceful(self, tmp_path: Path) -> None:
        sample = tmp_path / "mod.py"
        sample.write_text("def target_func():\n    return 42\n", encoding="utf-8")

        with patch(
            "live_repo_mcp.inspectors.search_cli.subprocess.run",
            side_effect=FileNotFoundError("Executable not found"),
        ):
            rg_matches, rg_trunc = run_ripgrep(tmp_path, "target_func", max_results=5)
            assert rg_trunc is False
            assert len(rg_matches) == 1
            assert rg_matches[0]["file"] == "mod.py"
            assert rg_matches[0]["line"] == 1

            sg_matches, sg_trunc = run_ast_grep(
                tmp_path, "def $FUNC(): $$$BODY", language="python"
            )
            assert sg_trunc is False
            assert len(sg_matches) == 1
            assert "ast-grep (sg) is not installed" in sg_matches[0]["snippet"]

    def test_run_ripgrep_max_results_truncation(self, tmp_path: Path) -> None:
        sample = tmp_path / "many.py"
        lines = [f"match_token_{i} = {i}" for i in range(15)]
        sample.write_text("\n".join(lines) + "\n", encoding="utf-8")

        matches, is_truncated = run_ripgrep(tmp_path, "match_token_", max_results=5)
        assert is_truncated is True
        assert len(matches) == 5
        assert matches[0]["line"] == 1
        assert matches[4]["line"] == 5

    def test_run_ripgrep_json_stream_parsing(self, tmp_path: Path) -> None:
        fake_lines = [
            json.dumps({"type": "begin", "data": {}}),
            json.dumps(
                {
                    "type": "match",
                    "data": {
                        "path": {"text": "src\\live_repo_mcp\\core\\path_guard.py"},
                        "line_number": 16,
                        "lines": {"text": "def resolve_read_path():\r\n"},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "match",
                    "data": {
                        "path": {"text": "src\\live_repo_mcp\\inspectors\\ast_outline.py"},
                        "line_number": 6,
                        "lines": {"text": "from live_repo_mcp.core.path_guard import resolve_read_path\n"},
                    },
                }
            ),
        ]
        fake_proc = subprocess.CompletedProcess(
            args=["rg"], returncode=0, stdout="\n".join(fake_lines), stderr=""
        )
        with patch("live_repo_mcp.inspectors.search_cli.subprocess.run", return_value=fake_proc):
            matches, trunc = run_ripgrep(Path("src"), "resolve_read_path", max_results=1)
            assert trunc is True
            assert len(matches) == 1
            assert matches[0] == {
                "file": "src/live_repo_mcp/core/path_guard.py",
                "line": 16,
                "snippet": "def resolve_read_path():",
            }

    def test_run_ast_grep_json_parsing_and_language_guard(self, tmp_path: Path) -> None:
        fake_json = json.dumps(
            [
                {
                    "file": "src\\live_repo_mcp\\app.py",
                    "range": {"start": {"line": 9, "column": 0}},
                    "lines": "def create_server():\r\n",
                }
            ]
        )
        fake_proc = subprocess.CompletedProcess(
            args=["sg"], returncode=0, stdout=fake_json, stderr=""
        )
        with patch("live_repo_mcp.inspectors.search_cli.subprocess.run", return_value=fake_proc) as m:
            matches, trunc = run_ast_grep(
                Path("src"), "def $F(): $$$", language="python", max_results=5
            )
            assert trunc is False
            assert len(matches) == 1
            assert matches[0] == {
                "file": "src/live_repo_mcp/app.py",
                "line": 10,
                "snippet": "def create_server():",
            }
            called_cmd = m.call_args[0][0]
            assert "--" in called_cmd
            assert called_cmd[-2] == "--"

        with pytest.raises(ValueError, match="Invalid language"):
            run_ast_grep(tmp_path, "def $F(): $$$", language="--malicious-flag")

    def test_search_truncates_long_snippets_and_enforces_byte_cap(self, tmp_path: Path) -> None:
        minified = tmp_path / "bundle.js"
        minified.write_text("var a = 1; " + ("x" * 1000) + " needle_token " + ("y" * 1000) + "\n", encoding="utf-8")

        with patch(
            "live_repo_mcp.inspectors.search_cli.subprocess.run",
            side_effect=FileNotFoundError("rg missing"),
        ):
            matches, trunc = run_ripgrep(tmp_path, "needle_token", max_results=5)
            assert trunc is False
            assert len(matches) == 1
            assert len(matches[0]["snippet"]) <= 200
            assert matches[0]["snippet"].endswith("...")

        # AST-grep multi-line body snippet and total byte budget
        big_body = "\n".join(f"    line_{i} = {'z' * 60}" for i in range(20))
        fake_items = [
            {
                "file": f"src/mod_{i}.py",
                "range": {"start": {"line": i, "column": 0}},
                "lines": f"def fn_{i}():\n{big_body}\n",
            }
            for i in range(45)
        ]
        fake_proc = subprocess.CompletedProcess(
            args=["sg"], returncode=0, stdout=json.dumps(fake_items), stderr=""
        )
        with patch("live_repo_mcp.inspectors.search_cli.subprocess.run", return_value=fake_proc):
            ast_matches, ast_trunc = run_ast_grep(
                Path("src"), "def $F(): $$$", language="python", max_results=50
            )
            assert ast_trunc is True
            assert len(ast_matches) < 45
            assert all(len(m["snippet"]) <= 240 for m in ast_matches)
            assert all(len(m["snippet"].splitlines()) <= 5 for m in ast_matches)
