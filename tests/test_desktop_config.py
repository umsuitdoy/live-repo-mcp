"""Tests for Desktop session configuration, OAuth 2.1 credentials, and write toggle."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import SecretStr, ValidationError

from live_repo_mcp.auth.oauth_provider import DEFAULT_ALLOWED_REDIRECT_URIS
from live_repo_mcp.desktop_config import (
    DesktopSettings,
    build_public_url,
    generate_client_id,
    generate_client_secret,
    generate_owner_passcode,
    load_settings,
    normalize_domain,
    save_settings,
    validate_project_root,
    validate_redirect_uri_pattern,
)


class TestDesktopConfig(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.temp_path = Path(self.temp_dir.name).resolve()
        self.repo_root = self._init_git_repo(self.temp_path / "project")
        (self.repo_root / "src").mkdir()

    def _init_git_repo(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, timeout=5)
        return path

    def test_normalize_domain_valid_hostnames(self):
        self.assertEqual(
            normalize_domain("clean-swift-mule.ngrok-free.app"),
            "clean-swift-mule.ngrok-free.app",
        )
        self.assertEqual(normalize_domain("localhost"), "localhost")
        self.assertEqual(normalize_domain("127.0.0.1"), "127.0.0.1")
        self.assertEqual(normalize_domain("example.com."), "example.com")

    def test_normalize_domain_valid_https_urls(self):
        self.assertEqual(
            normalize_domain("https://clean-swift-mule.ngrok-free.app"),
            "clean-swift-mule.ngrok-free.app",
        )
        self.assertEqual(
            normalize_domain("https://clean-swift-mule.ngrok-free.app/"),
            "clean-swift-mule.ngrok-free.app",
        )
        self.assertEqual(
            normalize_domain("  https://my-domain.org/  "),
            "my-domain.org",
        )

    def test_normalize_domain_rejects_invalid_inputs(self):
        with self.assertRaisesRegex(ValueError, "Only HTTPS URLs"):
            normalize_domain("http://clean-swift-mule.ngrok-free.app")
        with self.assertRaisesRegex(ValueError, "credentials"):
            normalize_domain("https://user:pass@example.com")
        with self.assertRaisesRegex(ValueError, "port"):
            normalize_domain("example.com:8000")
        with self.assertRaisesRegex(ValueError, "path"):
            normalize_domain("https://example.com/mcp")
        with self.assertRaisesRegex(ValueError, "query"):
            normalize_domain("example.com?query=1")
        with self.assertRaisesRegex(ValueError, "fragment"):
            normalize_domain("example.com#fragment")
        for bad in ("", "   ", "invalid domain with spaces.com", "https://exam\nple.com"):
            with self.assertRaises(ValueError):
                normalize_domain(bad)

    def test_validate_project_root(self):
        self.assertEqual(validate_project_root(self.repo_root), self.repo_root)
        with self.assertRaisesRegex(ValueError, "does not exist"):
            validate_project_root(self.temp_path / "missing")
        file_path = self.temp_path / "file.txt"
        file_path.write_text("hi", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "not a directory"):
            validate_project_root(file_path)
        plain = self.temp_path / "plain"
        plain.mkdir()
        with self.assertRaisesRegex(ValueError, "not inside a Git repository"):
            validate_project_root(plain)
        with self.assertRaisesRegex(ValueError, "subdirectory"):
            validate_project_root(self.repo_root / "src")

    def test_oauth_generators(self):
        cid1, cid2 = generate_client_id(), generate_client_id()
        sec1, sec2 = generate_client_secret(), generate_client_secret()
        pin1, pin2 = generate_owner_passcode(), generate_owner_passcode()
        self.assertTrue(cid1.startswith("live-repo-"))
        self.assertNotEqual(cid1, cid2)
        self.assertGreaterEqual(len(sec1), 32)
        self.assertNotEqual(sec1, sec2)
        self.assertGreaterEqual(len(pin1), 16)
        self.assertNotEqual(pin1, pin2)

    def test_build_public_url_has_clean_mcp_path(self):
        settings = DesktopSettings(
            project_root=self.repo_root,
            domain="clean-swift-mule.ngrok-free.app",
            port=8000,
        )
        self.assertEqual(
            build_public_url(settings),
            "https://clean-swift-mule.ngrok-free.app/mcp",
        )
        self.assertEqual(settings.allow_write, False)
        self.assertEqual(settings.allowed_redirect_uris, list(DEFAULT_ALLOWED_REDIRECT_URIS))

    def test_validate_redirect_uri_pattern(self):
        self.assertEqual(
            validate_redirect_uri_pattern("https://vertexaisearch.cloud.google.com/oauth-redirect"),
            "https://vertexaisearch.cloud.google.com/oauth-redirect",
        )
        self.assertEqual(
            validate_redirect_uri_pattern("http://127.0.0.1:8765/callback"),
            "http://127.0.0.1:8765/callback",
        )
        for bad in ("", "http://evil.example/cb", "javascript:alert(1)", "https://ok.test/a b"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_redirect_uri_pattern(bad)

    def test_desktop_settings_validation_and_redaction(self):
        for invalid_port in [0, -1, 65536, True, 8000.5]:
            with self.assertRaises(ValidationError):
                DesktopSettings(
                    project_root=self.repo_root,
                    domain="example.com",
                    port=invalid_port,
                )

        raw_bad_secret = "bad_secret_with_forbidden_char_12345*"
        with self.assertRaisesRegex(ValidationError, "URL-safe characters") as err:
            DesktopSettings(
                project_root=self.repo_root,
                domain="example.com",
                oauth_client_secret=raw_bad_secret,
            )
        self.assertNotIn(raw_bad_secret, str(err.exception))

        with self.assertRaisesRegex(ValidationError, "at least 12 characters"):
            DesktopSettings(
                project_root=self.repo_root,
                domain="example.com",
                owner_passcode=SecretStr("short"),
            )

    def test_save_and_load_settings_roundtrip_preserves_allow_write(self):
        config_file = self.temp_path / "desktop" / "session_config.json"
        settings = DesktopSettings(
            project_root=self.repo_root,
            domain="https://clean-swift-mule.ngrok-free.app",
            port=9000,
            oauth_client_id="live-repo-custom-client",
            oauth_client_secret=SecretStr("s" * 40),
            owner_passcode=SecretStr("p" * 20),
            allow_write=True,
        )

        save_settings(config_file, settings)
        self.assertTrue(config_file.is_file())

        loaded = load_settings(config_file)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.project_root, settings.project_root)
        self.assertEqual(loaded.domain, "clean-swift-mule.ngrok-free.app")
        self.assertEqual(loaded.port, 9000)
        self.assertEqual(loaded.oauth_client_id, "live-repo-custom-client")
        self.assertEqual(loaded.oauth_client_secret.get_secret_value(), "s" * 40)
        self.assertEqual(loaded.owner_passcode.get_secret_value(), "p" * 20)
        self.assertTrue(loaded.allow_write)
        self.assertEqual(build_public_url(loaded), "https://clean-swift-mule.ngrok-free.app/mcp")

    def test_failed_replace_keeps_existing_settings(self):
        config_file = self.temp_path / "settings.json"
        settings = DesktopSettings(project_root=self.repo_root, domain="example.com")
        save_settings(config_file, settings)
        original = config_file.read_bytes()

        with (
            patch("live_repo_mcp.desktop_config.os.replace", side_effect=OSError("replace failed")),
            self.assertRaises(OSError),
        ):
            save_settings(config_file, settings.model_copy(update={"port": 9000}))

        self.assertEqual(config_file.read_bytes(), original)
        self.assertFalse(list(config_file.parent.glob("*.tmp")))

    def test_load_settings_missing_corrupt_and_invalid(self):
        self.assertIsNone(load_settings(self.temp_path / "missing.json"))
        corrupt = self.temp_path / "corrupt.json"
        corrupt.write_text("{bad", encoding="utf-8")
        self.assertIsNone(load_settings(corrupt))

        config_file = self.temp_path / "settings.json"
        valid = {
            "project_root": str(self.repo_root),
            "domain": "example.com",
            "port": 8000,
            "oauth_client_id": "live-repo-valid-client",
            "oauth_client_secret": "s" * 32,
            "owner_passcode": "p" * 16,
            "allow_write": False,
        }
        for change in ({"port": True}, {"oauth_client_secret": 10**31}, {"allow_write": "yes"}):
            with self.subTest(change=change):
                config_file.write_text(json.dumps(valid | change), encoding="utf-8")
                self.assertIsNone(load_settings(config_file))


if __name__ == "__main__":
    unittest.main()
