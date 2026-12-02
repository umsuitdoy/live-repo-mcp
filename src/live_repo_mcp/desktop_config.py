"""Desktop session configuration, OAuth 2.1 credentials, and write toggle persistence."""

import json
import os
import re
import secrets
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated
from urllib.parse import urlparse

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
)

from live_repo_mcp.auth.oauth_provider import DEFAULT_ALLOWED_REDIRECT_URIS
from live_repo_mcp.tunnel import MCP_PATH

__all__ = [
    "DesktopSettings",
    "build_public_url",
    "generate_client_id",
    "generate_client_secret",
    "generate_owner_passcode",
    "load_settings",
    "normalize_domain",
    "save_settings",
    "validate_project_root",
    "validate_redirect_uri_pattern",
]

DOMAIN_REGEX = re.compile(
    r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
)
CLIENT_ID_REGEX = re.compile(r"[A-Za-z0-9._-]+")
SECRET_REGEX = re.compile(r"[A-Za-z0-9_-]+")


def normalize_domain(value: str) -> str:
    """Normalize and validate a domain or hostname (bare hostname or HTTPS URL)."""
    hostname = value.strip()
    if not hostname:
        raise ValueError("Domain cannot be empty.")
    scheme, separator, authority = hostname.partition("://")
    if separator:
        if scheme.lower() != "https":
            raise ValueError("Only HTTPS URLs or bare hostnames are accepted.")
        hostname = authority.removesuffix("/")
    for marker, component in (
        ("@", "user credentials"),
        (":", "a port"),
        ("/", "path segments"),
        ("\\", "path segments"),
        ("?", "query parameters"),
        ("#", "URL fragments"),
    ):
        if marker in hostname:
            raise ValueError(f"Domain must not contain {component}.")
    hostname = hostname.removesuffix(".")
    if len(hostname) > 253 or not DOMAIN_REGEX.fullmatch(hostname):
        raise ValueError("Invalid domain format.")
    return hostname.lower()


def validate_project_root(path: Path | str) -> Path:
    """Validate that the path is the root directory of a Git worktree."""
    target = Path(path).resolve()
    if not target.exists():
        raise ValueError(f"Path does not exist: {target}")
    if not target.is_dir():
        raise ValueError(f"Path is not a directory: {target}")
    try:
        res = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "--show-toplevel"],
            capture_output=True,
            encoding="utf-8",
            shell=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
        raise ValueError(f"Failed to execute git check on {target}: {exc}") from exc
    if res.returncode != 0:
        raise ValueError(f"Directory '{target}' is not inside a Git repository.")
    git_root = Path(res.stdout.rstrip("\r\n")).resolve()
    try:
        is_same = target.samefile(git_root)
    except (OSError, ValueError):
        is_same = target == git_root
    if not is_same:
        raise ValueError(
            f"Selected directory '{target}' is a subdirectory of Git repository '{git_root}'. Please select the repository root."
        )
    return target


def generate_client_id() -> str:
    """Generate a URL-safe OAuth 2.1 client identifier."""
    return f"live-repo-{secrets.token_urlsafe(12)}"


def generate_client_secret() -> str:
    """Generate a cryptographically secure OAuth 2.1 client secret (>=32 chars)."""
    return secrets.token_urlsafe(32)


def generate_owner_passcode() -> str:
    """Generate an owner consent passcode (>=16 URL-safe chars)."""
    return secrets.token_urlsafe(16)


def _validated_client_id(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) < 4 or len(cleaned) > 128:
        raise ValueError("OAuth client ID must be between 4 and 128 characters.")
    if not CLIENT_ID_REGEX.fullmatch(cleaned):
        raise ValueError(
            "OAuth client ID must use characters [A-Za-z0-9._-]."
        )
    return cleaned


def _validated_secret_value(
    secret: SecretStr | str, *, label: str, min_len: int
) -> str:
    raw = secret.get_secret_value() if isinstance(secret, SecretStr) else secret
    if len(raw) < min_len:
        raise ValueError(f"{label} must be at least {min_len} characters long.")
    if not SECRET_REGEX.fullmatch(raw):
        raise ValueError(
            f"{label} must use URL-safe characters [A-Za-z0-9_-]."
        )
    return raw


def validate_redirect_uri_pattern(pattern: str) -> str:
    """Validate an allowed OAuth redirect URI (or wildcard pattern)."""
    cleaned = pattern.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError("Redirect URI pattern must not be empty or contain whitespace.")
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https":
        if not host:
            raise ValueError(f"HTTPS redirect URI must include a host: {cleaned!r}")
        return cleaned
    if scheme == "http" and host in {"localhost", "127.0.0.1"}:
        return cleaned
    raise ValueError(
        f"Redirect URI must use https:// (or http://localhost / http://127.0.0.1): {cleaned!r}"
    )


class DesktopSettings(BaseModel):
    """Desktop/Web session configuration with OAuth 2.1 credentials and write toggle."""

    model_config = ConfigDict(hide_input_in_errors=True)

    project_root: Annotated[Path, AfterValidator(validate_project_root)]
    domain: Annotated[str, Field(strict=True), AfterValidator(normalize_domain)]
    port: int = Field(
        default=8000, strict=True, ge=1, le=65535, description="Local port (1-65535)"
    )
    oauth_client_id: str = Field(
        default_factory=generate_client_id,
        strict=True,
        description="Pre-registered OAuth 2.1 client identifier",
    )
    oauth_client_secret: SecretStr = Field(
        default_factory=lambda: SecretStr(generate_client_secret()),
        strict=True,
        description="OAuth 2.1 client secret (at least 32 characters)",
    )
    owner_passcode: SecretStr = Field(
        default_factory=lambda: SecretStr(generate_owner_passcode()),
        strict=True,
        description="Owner consent passcode for /oauth/consent (at least 12 characters)",
    )
    allowed_redirect_uris: list[str] = Field(
        default_factory=lambda: list(DEFAULT_ALLOWED_REDIRECT_URIS),
        description="Allowed OAuth redirect URI patterns",
    )
    allow_write: bool = Field(
        default=False,
        strict=True,
        description="Persistent write-mode toggle (defaults OFF; preserved once enabled)",
    )

    @field_validator("port", mode="before")
    @classmethod
    def _parse_port(cls, value: object) -> object:
        if isinstance(value, str) and value.strip().isdecimal():
            return int(value)
        return value

    @field_validator("oauth_client_id")
    @classmethod
    def _validate_client_id(cls, value: str) -> str:
        return _validated_client_id(value)

    @field_validator("oauth_client_secret")
    @classmethod
    def _validate_client_secret(cls, value: SecretStr) -> SecretStr:
        _validated_secret_value(value, label="OAuth client secret", min_len=32)
        return value

    @field_validator("owner_passcode")
    @classmethod
    def _validate_owner_passcode(cls, value: SecretStr) -> SecretStr:
        _validated_secret_value(value, label="Owner passcode", min_len=12)
        return value

    @field_validator("allowed_redirect_uris")
    @classmethod
    def _validate_redirect_uris(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("allowed_redirect_uris must not be empty.")
        deduped: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise TypeError("Redirect URI patterns must be strings.")
            validated = validate_redirect_uri_pattern(item)
            if validated not in deduped:
                deduped.append(validated)
        return deduped


def build_public_url(settings: DesktopSettings) -> str:
    """Build the clean HTTPS MCP endpoint URL (no secret in URL path)."""
    return f"https://{settings.domain}{MCP_PATH}"


def save_settings(path: Path, settings: DesktopSettings) -> None:
    """Atomically write session settings to disk without corrupting existing files."""
    target = Path(path).resolve()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {
        "project_root": str(settings.project_root),
        "domain": settings.domain,
        "port": settings.port,
        "oauth_client_id": settings.oauth_client_id,
        "oauth_client_secret": settings.oauth_client_secret.get_secret_value(),
        "owner_passcode": settings.owner_passcode.get_secret_value(),
        "allowed_redirect_uris": list(settings.allowed_redirect_uris),
        "allow_write": settings.allow_write,
    }
    temp_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent, suffix=".tmp", delete=False
        ) as f:
            temp_path = Path(f.name)
            if os.name != "nt":
                os.chmod(temp_path, 0o600)
            json.dump(payload, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, target)
    except BaseException:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        raise


def load_settings(path: Path) -> DesktopSettings | None:
    """Load session settings from file. Returns None if missing or invalid."""
    try:
        target = Path(path)
        if not target.is_file():
            return None
        raw = target.read_text(encoding="utf-8")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = yaml.safe_load(raw)
        if not isinstance(data, dict):
            return None
        return DesktopSettings.model_validate(data)
    except (OSError, ValueError, RecursionError, yaml.YAMLError):
        return None
