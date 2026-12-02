"""Verification tests for LiveRepoMCP scaffold and configuration (TASK-01)."""

import tomllib
import unittest
from pathlib import Path

import yaml


class TestScaffold(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parent.parent

    def test_pyproject_toml_configuration(self):
        pyproject_path = self.repo_root / "pyproject.toml"
        self.assertTrue(pyproject_path.is_file(), "pyproject.toml must exist")

        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)

        # Build backend
        self.assertEqual(data.get("build-system", {}).get("build-backend"), "hatchling.build")

        # Project metadata
        project = data.get("project", {})
        self.assertEqual(project.get("name"), "live-repo-mcp")
        self.assertEqual(project.get("version"), "2.2.0")
        description = project.get("description", "")
        self.assertTrue(description)
        self.assertFalse(description.startswith("Read-Only"))
        self.assertEqual(project.get("license"), "MIT")
        self.assertIn("LICENSE", project.get("license-files", []))
        self.assertTrue((self.repo_root / "LICENSE").is_file())
        self.assertEqual(project.get("requires-python"), ">=3.11")

        # PyPI metadata
        keywords = project.get("keywords", [])
        self.assertIn("mcp", keywords)
        self.assertIn("model-context-protocol", keywords)
        classifiers = project.get("classifiers", [])
        self.assertIn("Programming Language :: Python :: 3.11", classifiers)
        self.assertFalse(
            any(c.startswith("License ::") for c in classifiers),
            "PEP 639 license expression should not duplicate deprecated License :: classifiers",
        )
        urls = project.get("urls", {})
        for url_key in ("Homepage", "Repository", "Issues"):
            self.assertIn("live-repo-mcp", urls.get(url_key, ""))

        # Core dependencies
        deps = project.get("dependencies", [])
        dep_names = [d.split(">=")[0].strip() for d in deps]
        expected_deps = ["fastmcp", "pydantic", "pyyaml", "python-frontmatter", "jedi"]
        for expected in expected_deps:
            self.assertIn(expected, dep_names, f"Missing core dependency: {expected}")

        # Dev dependencies
        dev_deps = project.get("optional-dependencies", {}).get("dev", [])
        dev_names = [d.split(">=")[0].strip() for d in dev_deps]
        self.assertIn("pytest", dev_names)
        self.assertIn("ruff", dev_names)

        # CLI scripts
        scripts = project.get("scripts", {})
        self.assertEqual(scripts.get("live-repo-mcp"), "live_repo_mcp.cli:main")
        self.assertEqual(scripts.get("live-repo"), "live_repo_mcp.cli:main")
        self.assertEqual(scripts.get("live-repo-web"), "live_repo_mcp.web_cli:main")
        self.assertEqual(scripts.get("live-repo-desktop"), "live_repo_mcp.desktop_ui:main")
        self.assertEqual(scripts.get("live-repo-server"), "live_repo_mcp.app:main")

        # Wheel packaging includes src/live_repo_mcp and bridge asset
        wheel_cfg = (
            data.get("tool", {})
            .get("hatch", {})
            .get("build", {})
            .get("targets", {})
            .get("wheel", {})
        )
        self.assertIn("src/live_repo_mcp", wheel_cfg.get("packages", []))
        self.assertTrue(
            (self.repo_root / "src" / "live_repo_mcp" / "inspectors" / "codegraph_bridge.cjs").is_file()
        )

    def test_projects_yaml_configuration(self):
        config_path = self.repo_root / "config" / "projects.example.yaml"
        self.assertTrue(config_path.is_file(), "The public registry sample must exist")

        with open(config_path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f)

        self.assertIn("projects", cfg)
        self.assertIn("live-repo-mcp", cfg["projects"])
        repo_cfg = cfg["projects"]["live-repo-mcp"]
        self.assertEqual(repo_cfg.get("root_path"), ".")
        self.assertEqual(repo_cfg.get("language"), "python")
        self.assertIn("README.md", repo_cfg.get("entry_docs", []))

    def test_directory_scaffold_and_inits(self):
        expected_inits = [
            "src/live_repo_mcp/__init__.py",
            "src/live_repo_mcp/auth/__init__.py",
            "src/live_repo_mcp/core/__init__.py",
            "src/live_repo_mcp/inspectors/__init__.py",
            "src/live_repo_mcp/tools/__init__.py",
            "src/live_repo_mcp/writers/__init__.py",
            "tests/__init__.py",
        ]
        for rel_path in expected_inits:
            file_path = self.repo_root / rel_path
            self.assertTrue(file_path.is_file(), f"File {rel_path} must exist")


if __name__ == "__main__":
    unittest.main()
