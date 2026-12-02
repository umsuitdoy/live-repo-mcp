"""Unit and integration tests for the atomic multi-file patch engine."""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from live_repo_mcp.core.write_guard import MAX_FILE_BYTES
from live_repo_mcp.inspectors.git_cli import get_tree_state
from live_repo_mcp.schemas import (
    AppliedFileResult,
    ApplyEditsInput,
    ApplyEditsOutput,
    FileEdit,
)
from live_repo_mcp.writers import apply_edits_batch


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
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)

    (repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    (repo / "config.json").write_text('{\n  "port": 8000\n}\n', encoding="utf-8")

    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True, timeout=5)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True, timeout=5
    )
    return repo


def test_write_schemas_validation() -> None:
    with pytest.raises(ValidationError):
        FileEdit(kind="replace", path="app.py", old_text="", new_text="x")
    with pytest.raises(ValidationError):
        FileEdit(kind="replace", path="app.py", old_text=None, new_text="x")
    with pytest.raises(ValidationError):
        FileEdit(kind="create", path="app.py", old_text="x", new_text="y")
    with pytest.raises(ValidationError):
        FileEdit(kind="create", path="app.py", old_text="", new_text="y")

    with pytest.raises(ValidationError):
        ApplyEditsInput(project_id="p", edits=[])
    with pytest.raises(ValidationError):
        ApplyEditsInput(
            project_id="p",
            edits=[FileEdit(kind="create", path=f"f{i}.txt", new_text="x") for i in range(16)],
        )

    res_item = AppliedFileResult(path="app.py", action="modified", replacements=1)
    assert res_item.action == "modified"


def test_apply_edits_batch_replace_and_create(git_repo: Path) -> None:
    out = apply_edits_batch(
        git_repo,
        "demo",
        [
            {
                "kind": "replace",
                "path": "app.py",
                "old_text": "return 'hello'",
                "new_text": "return 'world'",
            },
            {
                "kind": "create",
                "path": "nested/new_mod.py",
                "new_text": "VALUE = 42\n",
            },
        ],
    )
    assert isinstance(out, ApplyEditsOutput)
    assert out.project_id == "demo"
    assert out.tree_state.is_dirty is True
    assert [(a.path, a.action, a.replacements) for a in out.applied] == [
        ("app.py", "modified", 1),
        ("nested/new_mod.py", "created", 0),
    ]
    assert "--- a/app.py" in out.diff
    assert "+++ b/app.py" in out.diff
    assert "-    return 'hello'" in out.diff
    assert "+    return 'world'" in out.diff
    # Newly created files are confirmed in `applied` without echoing full content into `diff`
    assert "--- /dev/null" not in out.diff
    assert "nested/new_mod.py" not in out.diff
    assert "+VALUE = 42" not in out.diff
    assert out.diff_truncated is False

    assert (git_repo / "app.py").read_text(encoding="utf-8") == "def greet():\n    return 'world'\n"
    assert (git_repo / "nested" / "new_mod.py").read_text(encoding="utf-8") == "VALUE = 42\n"

    # Create-only batch leaves diff empty instead of echoing the new file body
    create_only = apply_edits_batch(
        git_repo,
        "demo",
        [{"kind": "create", "path": "nested/another.py", "new_text": "X = 1\nY = 2\n"}],
    )
    assert create_only.diff == ""
    assert create_only.diff_truncated is False
    assert [(a.path, a.action, a.replacements) for a in create_only.applied] == [
        ("nested/another.py", "created", 0),
    ]


def test_apply_edits_batch_multiple_replaces_same_file_and_create_then_replace(
    git_repo: Path,
) -> None:
    (git_repo / "multi.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
    out = apply_edits_batch(
        git_repo,
        "demo",
        [
            {"kind": "replace", "path": "multi.py", "old_text": "a = 1", "new_text": "a = 10"},
            {"kind": "replace", "path": "multi.py", "old_text": "a = 10\nb = 2", "new_text": "a = 10\nb = 20"},
            {"kind": "create", "path": "created.py", "new_text": "x = 1\n"},
            {"kind": "replace", "path": "created.py", "old_text": "x = 1", "new_text": "x = 99"},
        ],
    )
    assert [(a.path, a.action, a.replacements) for a in out.applied] == [
        ("multi.py", "modified", 2),
        ("created.py", "created", 1),
    ]
    assert (git_repo / "multi.py").read_text(encoding="utf-8") == "a = 10\nb = 20\n"
    assert (git_repo / "created.py").read_text(encoding="utf-8") == "x = 99\n"


def test_apply_edits_batch_preserves_crlf(git_repo: Path) -> None:
    crlf_path = git_repo / "win.py"
    crlf_path.write_bytes(b"def f():\r\n    return 1\r\n")

    apply_edits_batch(
        git_repo,
        "demo",
        [
            {
                "kind": "replace",
                "path": "win.py",
                "old_text": "def f():\n    return 1",
                "new_text": "def f():\n    return 2",
            },
            {
                "kind": "create",
                "path": "new_crlf.txt",
                "new_text": "line1\r\nline2\r\n",
            },
        ],
    )
    assert crlf_path.read_bytes() == b"def f():\r\n    return 2\r\n"
    assert (git_repo / "new_crlf.txt").read_bytes() == b"line1\r\nline2\r\n"


def test_apply_edits_batch_atomic_rollback_on_syntax_and_validation_errors(
    git_repo: Path,
) -> None:
    original_app = (git_repo / "app.py").read_bytes()
    original_json = (git_repo / "config.json").read_bytes()

    # Syntax error in 2nd Python file must leave 1st file untouched and not create new dirs
    with pytest.raises(ValueError, match="Python syntax error in new_pkg/bad.py line 1"):
        apply_edits_batch(
            git_repo,
            "demo",
            [
                {
                    "kind": "replace",
                    "path": "app.py",
                    "old_text": "return 'hello'",
                    "new_text": "return 'changed'",
                },
                {
                    "kind": "create",
                    "path": "new_pkg/bad.py",
                    "new_text": "def broken(:\n    pass\n",
                },
            ],
        )
    assert (git_repo / "app.py").read_bytes() == original_app
    assert not (git_repo / "new_pkg").exists()

    # JSON syntax error in 2nd file leaves 1st file untouched
    with pytest.raises(ValueError, match="JSON syntax error in config.json line"):
        apply_edits_batch(
            git_repo,
            "demo",
            [
                {
                    "kind": "replace",
                    "path": "app.py",
                    "old_text": "return 'hello'",
                    "new_text": "return 'changed'",
                },
                {
                    "kind": "replace",
                    "path": "config.json",
                    "old_text": '"port": 8000',
                    "new_text": '"port": ',
                },
            ],
        )
    assert (git_repo / "app.py").read_bytes() == original_app
    assert (git_repo / "config.json").read_bytes() == original_json

    # Not-found old_text / ambiguous old_text / existing create / missing file leave 1st file untouched
    (git_repo / "dup.py").write_text("x = 1\nx = 1\n", encoding="utf-8")
    cases = [
        ({"kind": "replace", "path": "app.py", "old_text": "missing", "new_text": "x"}, ValueError, "old_text not found"),
        ({"kind": "replace", "path": "dup.py", "old_text": "x = 1", "new_text": "x = 2"}, ValueError, "matched 2 locations"),
        ({"kind": "create", "path": "config.json", "new_text": "{}"}, FileExistsError, "already exists"),
        ({"kind": "replace", "path": "no_such.py", "old_text": "a", "new_text": "b"}, FileNotFoundError, "does not exist"),
        ({"kind": "create", "path": "app.py/sub.py", "new_text": "x = 1\n"}, NotADirectoryError, "is a file"),
    ]
    for second_edit, exc_type, msg in cases:
        with pytest.raises(exc_type, match=msg):
            apply_edits_batch(
                git_repo,
                "demo",
                [
                    {
                        "kind": "replace",
                        "path": "app.py",
                        "old_text": "return 'hello'",
                        "new_text": "return 'changed'",
                    },
                    second_edit,
                ],
            )
        assert (git_repo / "app.py").read_bytes() == original_app


def test_apply_edits_batch_worktree_fingerprint_guard(git_repo: Path) -> None:
    initial_fp = get_tree_state(git_repo).worktree_fingerprint

    # Passing current fingerprint succeeds
    out = apply_edits_batch(
        git_repo,
        "demo",
        [{"kind": "create", "path": "ok.txt", "new_text": "ok\n"}],
        expected_worktree_fingerprint=initial_fp,
    )
    assert out.tree_state.worktree_fingerprint != initial_fp

    # Passing stale fingerprint fails cleanly without touching files
    with pytest.raises(ValueError, match=initial_fp):
        apply_edits_batch(
            git_repo,
            "demo",
            [{"kind": "create", "path": "blocked.txt", "new_text": "no\n"}],
            expected_worktree_fingerprint=initial_fp,
        )
    assert not (git_repo / "blocked.txt").exists()


def test_apply_edits_batch_limits_and_binary_rejection(git_repo: Path) -> None:
    with pytest.raises(ValueError, match="not be empty"):
        apply_edits_batch(git_repo, "demo", [])

    with pytest.raises(ValueError, match="Too many edits"):
        apply_edits_batch(
            git_repo,
            "demo",
            [{"kind": "create", "path": f"f{i}.txt", "new_text": "x"} for i in range(16)],
        )

    # Single file exceeding MAX_FILE_BYTES
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        apply_edits_batch(
            git_repo,
            "demo",
            [{"kind": "create", "path": "big.txt", "new_text": "a" * (MAX_FILE_BYTES + 1)}],
        )

    # Batch exceeding MAX_BATCH_BYTES (5 x 220KB > 1MB)
    chunk = "a" * (220 * 1024)
    with pytest.raises(ValueError, match="Total staged batch size"):
        apply_edits_batch(
            git_repo,
            "demo",
            [{"kind": "create", "path": f"b{i}.txt", "new_text": chunk} for i in range(5)],
        )
    assert not (git_repo / "b0.txt").exists()

    # Binary file and non-UTF-8 file rejection
    (git_repo / "bin.dat").write_bytes(b"abc\x00def")
    with pytest.raises(ValueError, match="binary"):
        apply_edits_batch(
            git_repo,
            "demo",
            [{"kind": "replace", "path": "bin.dat", "old_text": "abc", "new_text": "xyz"}],
        )

    (git_repo / "bad_utf8.txt").write_bytes(b"\xff\xfe\xfd")
    with pytest.raises(ValueError, match="not valid UTF-8"):
        apply_edits_batch(
            git_repo,
            "demo",
            [{"kind": "replace", "path": "bad_utf8.txt", "old_text": "a", "new_text": "b"}],
        )


def test_apply_edits_batch_diff_truncation_and_tmp_cleanup(git_repo: Path) -> None:
    old_block = "\n".join(f"line_{i} = {i}" for i in range(250)) + "\n"
    new_block = "\n".join(f"line_{i} = {i + 1000}" for i in range(250)) + "\n"
    (git_repo / "long.py").write_text(old_block, encoding="utf-8")
    out = apply_edits_batch(
        git_repo,
        "demo",
        [{"kind": "replace", "path": "long.py", "old_text": old_block, "new_text": new_block}],
    )
    assert out.diff_truncated is True
    assert "[... Truncated:" in out.diff

    original_app = (git_repo / "app.py").read_bytes()
    with (
        patch("live_repo_mcp.writers.patch_engine.os.replace", side_effect=OSError("io fail")),
        pytest.raises(OSError),
    ):
        apply_edits_batch(
            git_repo,
            "demo",
            [{"kind": "replace", "path": "app.py", "old_text": "hello", "new_text": "hi"}],
        )
    assert (git_repo / "app.py").read_bytes() == original_app
    assert list(git_repo.glob("*.tmp")) == []
