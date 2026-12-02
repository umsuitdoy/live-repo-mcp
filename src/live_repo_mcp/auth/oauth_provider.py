"""OAuth 2.1 authorization server provider with interactive owner consent."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import unquote

from fastmcp.server.auth import OAuthProvider
from fastmcp.server.auth.auth import TokenHandler
from fastmcp.server.auth.handlers.authorize import AuthorizationHandler
from fastmcp.server.auth.redirect_validation import (
    build_client_redirect,
    validate_redirect_uri,
)
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.handlers.revoke import RevocationHandler
from mcp.server.auth.middleware.client_auth import (
    AuthenticationError,
    ClientAuthenticator,
)
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.server.auth.routes import build_metadata, cors_middleware
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import (
    InvalidRedirectUriError,
    OAuthClientInformationFull,
    OAuthToken,
)
from mcp.shared.auth_utils import check_resource_allowed
from pydantic import AnyUrl, Field
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

logger = logging.getLogger("live_repo_mcp.oauth")

DEFAULT_ALLOWED_REDIRECT_URIS: tuple[str, ...] = (
    "https://vertexaisearch.cloud.google.com/oauth-redirect",
    "https://oauth-redirect.googleusercontent.com/r/*",
    "https://*.googleusercontent.com/*",
)

_MAX_PENDING_TRANSACTIONS = 64
_CONSENT_TXN_TTL_SECONDS = 300
_MAX_FAILED_PASSCODE_ATTEMPTS = 5
_DEFAULT_REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600
_CONSENT_CSP = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"

_authorize_logged: ContextVar[bool] = ContextVar("_authorize_logged", default=False)


def _hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sanitize_uri_for_log(uri: str | AnyUrl) -> str:
    return str(uri).split("?", 1)[0].split("#", 1)[0]


def _consent_html_response(body: str, *, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        content=body,
        status_code=status_code,
        headers={
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": _CONSENT_CSP,
        },
    )


def clear_oauth_state(state_file: Path) -> None:
    """Remove persisted OAuth state (tokens and dynamic clients)."""
    Path(state_file).unlink(missing_ok=True)


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    resolved = Path(target).resolve()
    resolved.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=resolved.parent,
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            if os.name != "nt":
                os.chmod(temp_path, 0o600)
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, resolved)
    except BaseException:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        raise


@dataclass
class _PendingConsent:
    client_id: str
    params: AuthorizationParams
    expires_at: float
    csrf_token: str
    failed_attempts: int = 0


@dataclass
class _TokenRecord:
    client_id: str
    scopes: list[str]
    expires_at: int | None
    resource: str | None
    paired_hash: str | None = None


class _StaticOAuthClient(OAuthClientInformationFull):
    """Pre-registered static client whose redirect URIs match allowed patterns."""

    allowed_redirect_uri_patterns: tuple[str, ...] = Field(default=(), exclude=True)

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is None:
            raise InvalidRedirectUriError("redirect_uri is required")
        if not validate_redirect_uri(
            redirect_uri, list(self.allowed_redirect_uri_patterns)
        ):
            raise InvalidRedirectUriError(
                f"Redirect URI '{redirect_uri}' is not allowed."
            )
        return redirect_uri

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        if requested_scope is None or requested_scope == "":
            return None
        return super().validate_scope(requested_scope)


class _DcrOAuthClient(OAuthClientInformationFull):
    """DCR client enforcing both registered URIs and server-wide URI patterns."""

    allowed_redirect_uri_patterns: tuple[str, ...] = Field(default=(), exclude=True)
    client_secret_sha256: str | None = Field(default=None, exclude=True)

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        resolved = super().validate_redirect_uri(redirect_uri)
        if not validate_redirect_uri(
            resolved, list(self.allowed_redirect_uri_patterns)
        ):
            raise InvalidRedirectUriError(
                f"Redirect URI '{resolved}' is not allowed."
            )
        return resolved

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        if requested_scope is None or requested_scope == "":
            return None
        return super().validate_scope(requested_scope)


class _LiveRepoClientAuthenticator(ClientAuthenticator):
    """Authenticate static clients via Basic/POST and DCR clients via hashed secrets."""

    @staticmethod
    def _parse_basic_header(auth_header: str) -> tuple[str, str] | None:
        if auth_header[:6].lower() != "basic ":
            return None
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
        except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
            raise AuthenticationError("Invalid Basic authentication header") from exc
        if ":" not in decoded:
            raise AuthenticationError("Invalid Basic authentication header")
        raw_id, raw_secret = decoded.split(":", 1)
        return unquote(raw_id), unquote(raw_secret)

    async def authenticate_request(
        self, request: Request
    ) -> OAuthClientInformationFull:
        form_data = await request.form()
        raw_form_client_id = form_data.get("client_id")
        if raw_form_client_id is not None and not isinstance(raw_form_client_id, str):
            raise AuthenticationError("Invalid client_id")
        form_client_id = raw_form_client_id

        basic_creds = self._parse_basic_header(request.headers.get("Authorization", ""))
        if basic_creds is not None:
            basic_id, basic_secret = basic_creds
            if form_client_id and form_client_id != basic_id:
                raise AuthenticationError("Client ID mismatch in Basic auth")
            client_id = form_client_id or basic_id
            if not form_client_id:
                request._form = FormData(
                    [*form_data.multi_items(), ("client_id", client_id)]
                )
        else:
            basic_secret = None
            client_id = form_client_id

        if not client_id:
            raise AuthenticationError("Missing client_id")

        client = await self.provider.get_client(client_id)
        if not client:
            raise AuthenticationError("Invalid client_id")

        raw_form_secret = form_data.get("client_secret")
        form_secret = raw_form_secret if isinstance(raw_form_secret, str) else None

        if basic_secret is not None and form_secret is not None:
            raise AuthenticationError("Multiple client authentication methods used")

        if isinstance(client, _StaticOAuthClient):
            provided_secret = basic_secret if basic_secret is not None else form_secret
            if not client.client_secret:
                raise AuthenticationError(
                    "Client is registered for secret-based authentication but has no stored secret"
                )
            if not provided_secret:
                raise AuthenticationError("Client secret is required")
            if not hmac.compare_digest(
                client.client_secret.encode("utf-8"),
                provided_secret.encode("utf-8"),
            ):
                raise AuthenticationError("Invalid client_secret")
            return client

        if isinstance(client, _DcrOAuthClient):
            method = client.token_endpoint_auth_method
            if method == "none":
                return client
            if method == "client_secret_basic":
                if basic_secret is None:
                    raise AuthenticationError(
                        "Missing or invalid Basic authentication in Authorization header"
                    )
                provided_secret = basic_secret
            elif method == "client_secret_post":
                if form_secret is None:
                    raise AuthenticationError("Client secret is required")
                provided_secret = form_secret
            else:
                raise AuthenticationError(f"Unsupported auth method: {method}")

            if not client.client_secret_sha256:
                raise AuthenticationError(
                    "Client is registered for secret-based authentication but has no stored secret"
                )
            if not hmac.compare_digest(
                client.client_secret_sha256,
                _hash_secret(provided_secret),
            ):
                raise AuthenticationError("Invalid client_secret")
            if (
                client.client_secret_expires_at
                and client.client_secret_expires_at < int(time.time())
            ):
                raise AuthenticationError("Client secret has expired")
            return client

        return await super().authenticate_request(request)


class _LiveRepoAuthorizationHandler(AuthorizationHandler):
    """Authorization handler that logs rejected redirect URIs without leaking secrets."""

    async def handle(self, request: Request) -> Response:
        token = _authorize_logged.set(False)
        try:
            response = await super().handle(request)
            if response.status_code == 400 and not _authorize_logged.get():
                await self._log_redirect_rejection_if_applicable(request, response)
            return response
        finally:
            _authorize_logged.reset(token)

    async def _log_redirect_rejection_if_applicable(
        self, request: Request, response: Response
    ) -> None:
        raw_body = getattr(response, "body", None)
        if not raw_body:
            return
        try:
            payload = json.loads(bytes(raw_body))
        except (ValueError, TypeError):
            return
        description = str(payload.get("error_description") or "")
        if (
            payload.get("error") != "invalid_request"
            or "redirect" not in description.lower()
        ):
            return
        params = (
            request.query_params
            if request.method == "GET"
            else await request.form()
        )
        client_id = params.get("client_id")
        redirect_uri = params.get("redirect_uri")
        if isinstance(client_id, str) and isinstance(redirect_uri, str):
            logger.info(
                'event="authorize" client_id=%s redirect_uri=%s allowed=%s',
                client_id,
                _sanitize_uri_for_log(redirect_uri),
                False,
            )


class LiveRepoOAuthProvider(OAuthProvider):
    """OAuth 2.1 provider supporting static + DCR clients and owner passcode consent."""

    def __init__(
        self,
        *,
        base_url: str,
        client_id: str,
        client_secret: str,
        owner_passcode: str,
        allowed_redirect_uris: Sequence[str] | None = None,
        state_file: Path | None = None,
        access_token_ttl: int = 3600,
        auth_code_ttl: int = 300,
    ) -> None:
        if not client_id or not client_secret:
            raise ValueError("client_id and client_secret must be non-empty.")
        if not owner_passcode:
            raise ValueError("owner_passcode must be non-empty.")
        if access_token_ttl <= 0 or auth_code_ttl <= 0:
            raise ValueError("Token and code TTLs must be positive.")

        super().__init__(
            base_url=base_url,
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=["mcp"],
                default_scopes=["mcp"],
            ),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=["mcp"],
        )

        self.allowed_redirect_uris: tuple[str, ...] = tuple(
            DEFAULT_ALLOWED_REDIRECT_URIS
            if allowed_redirect_uris is None
            else allowed_redirect_uris
        )
        self._state_file = Path(state_file) if state_file is not None else None
        self._owner_passcode = owner_passcode
        self._static_client_id = client_id
        self._access_token_ttl = access_token_ttl
        self._auth_code_ttl = auth_code_ttl
        self._lock = threading.RLock()

        self._static_client = _StaticOAuthClient(
            client_id=client_id,
            client_secret=client_secret,
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="client_secret_post",
            scope="mcp",
            allowed_redirect_uri_patterns=self.allowed_redirect_uris,
        )
        self._dcr_clients: dict[str, _DcrOAuthClient] = {}
        self._pending_txns: dict[str, _PendingConsent] = {}
        self._auth_codes: dict[str, AuthorizationCode] = {}
        self._access_tokens: dict[str, _TokenRecord] = {}
        self._refresh_tokens: dict[str, _TokenRecord] = {}

        if self._state_file is not None:
            self._load_state()

    def _load_state(self) -> None:
        if self._state_file is None or not self._state_file.is_file():
            return
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Ignoring unreadable OAuth state file: %s", exc)
            return
        if not isinstance(data, dict):
            return

        now = time.time()
        clients_raw = data.get("clients")
        if isinstance(clients_raw, dict):
            for cid, entry in clients_raw.items():
                if not isinstance(entry, dict) or cid == self._static_client_id:
                    continue
                try:
                    secret_hash = entry.get("client_secret_sha256")
                    client_payload = {
                        k: v for k, v in entry.items() if k != "client_secret_sha256"
                    }
                    client_payload["client_secret"] = None
                    client = _DcrOAuthClient.model_validate(client_payload)
                    client.allowed_redirect_uri_patterns = self.allowed_redirect_uris
                    client.client_secret_sha256 = (
                        secret_hash if isinstance(secret_hash, str) else None
                    )
                    self._dcr_clients[client.client_id] = client
                except Exception as exc:  # noqa: BLE001 - Skip invalid persisted entries cleanly.
                    logger.warning("Skipping invalid persisted OAuth client %s: %s", cid, exc)

        self._access_tokens = self._load_token_map(data.get("access_tokens"), now, "refresh_token_hash")
        self._refresh_tokens = self._load_token_map(data.get("refresh_tokens"), now, "access_token_hash")

    @staticmethod
    def _load_token_map(
        raw_map: Any, now: float, pair_key: str
    ) -> dict[str, _TokenRecord]:
        records: dict[str, _TokenRecord] = {}
        if not isinstance(raw_map, dict):
            return records
        for token_hash, entry in raw_map.items():
            if not isinstance(token_hash, str) or not isinstance(entry, dict):
                continue
            expires_at = entry.get("expires_at")
            if isinstance(expires_at, int) and expires_at < now:
                continue
            client_id = entry.get("client_id")
            scopes = entry.get("scopes")
            if not isinstance(client_id, str) or not isinstance(scopes, list):
                continue
            resource = entry.get("resource")
            paired = entry.get(pair_key)
            records[token_hash] = _TokenRecord(
                client_id=client_id,
                scopes=[str(s) for s in scopes],
                expires_at=expires_at if isinstance(expires_at, int) else None,
                resource=resource if isinstance(resource, str) else None,
                paired_hash=paired if isinstance(paired, str) else None,
            )
        return records

    def _save_state(self) -> None:
        if self._state_file is None:
            return
        clients_payload: dict[str, Any] = {}
        for cid, client in self._dcr_clients.items():
            dumped = client.model_dump(mode="json", exclude={"client_secret"})
            if client.client_secret_sha256 is not None:
                dumped["client_secret_sha256"] = client.client_secret_sha256
            clients_payload[cid] = dumped

        payload = {
            "version": 1,
            "clients": clients_payload,
            "access_tokens": {
                token_hash: {
                    "client_id": record.client_id,
                    "scopes": record.scopes,
                    "expires_at": record.expires_at,
                    "resource": record.resource,
                    "refresh_token_hash": record.paired_hash,
                }
                for token_hash, record in self._access_tokens.items()
            },
            "refresh_tokens": {
                token_hash: {
                    "client_id": record.client_id,
                    "scopes": record.scopes,
                    "expires_at": record.expires_at,
                    "resource": record.resource,
                    "access_token_hash": record.paired_hash,
                }
                for token_hash, record in self._refresh_tokens.items()
            },
        }
        _atomic_write_json(self._state_file, payload)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if client_id == self._static_client_id:
            return self._static_client
        with self._lock:
            return self._dcr_clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            raise RegistrationError("invalid_client_metadata", "client_id is required.")
        if client_info.client_id == self._static_client_id:
            raise RegistrationError(
                "invalid_client_metadata", "Reserved client_id cannot be registered."
            )

        if client_info.scope:
            valid_scopes = set(
                self.client_registration_options.valid_scopes
                if self.client_registration_options
                and self.client_registration_options.valid_scopes is not None
                else ["mcp"]
            )
            requested = set(client_info.scope.split())
            invalid = requested - valid_scopes
            if invalid:
                raise RegistrationError(
                    "invalid_client_metadata",
                    f"Requested scopes are not valid: {', '.join(sorted(invalid))}",
                )
        else:
            client_info.scope = "mcp"

        redirect_uris = client_info.redirect_uris or []
        patterns = list(self.allowed_redirect_uris)
        allowed = bool(redirect_uris) and all(
            validate_redirect_uri(uri, patterns) for uri in redirect_uris
        )
        logger.info(
            'event="register_client" client_id=%s redirect_uris=%s allowed=%s',
            client_info.client_id,
            [_sanitize_uri_for_log(uri) for uri in redirect_uris],
            allowed,
        )
        if not allowed:
            raise RegistrationError(
                "invalid_redirect_uri",
                "One or more redirect_uris are missing or not allowed.",
            )

        secret_hash = (
            _hash_secret(client_info.client_secret)
            if client_info.client_secret
            else None
        )
        stored_data = client_info.model_dump()
        stored_data["client_secret"] = None
        dcr_client = _DcrOAuthClient.model_validate(stored_data)
        dcr_client.allowed_redirect_uri_patterns = self.allowed_redirect_uris
        dcr_client.client_secret_sha256 = secret_hash

        with self._lock:
            self._dcr_clients[dcr_client.client_id] = dcr_client
            self._save_state()

    def _purge_expired_txns_locked(self, now: float) -> None:
        expired = [
            txn_id
            for txn_id, txn in self._pending_txns.items()
            if txn.expires_at <= now
        ]
        for txn_id in expired:
            del self._pending_txns[txn_id]

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if not client.client_id:
            raise AuthorizeError("invalid_client", "Client ID is required.")

        allowed = validate_redirect_uri(
            params.redirect_uri, list(self.allowed_redirect_uris)
        )
        logger.info(
            'event="authorize" client_id=%s redirect_uri=%s allowed=%s',
            client.client_id,
            _sanitize_uri_for_log(params.redirect_uri),
            allowed,
        )
        _authorize_logged.set(True)
        if not allowed:
            raise AuthorizeError("invalid_request", "Redirect URI is not allowed.")

        if params.resource and self._resource_url:
            resource_url = str(self._resource_url)
            if not (
                check_resource_allowed(params.resource, resource_url)
                or check_resource_allowed(resource_url, params.resource)
            ):
                raise AuthorizeError(
                    "invalid_target",  # type: ignore[arg-type]
                    "Resource does not match this server.",
                )

        now = time.time()
        with self._lock:
            self._purge_expired_txns_locked(now)
            if len(self._pending_txns) >= _MAX_PENDING_TRANSACTIONS:
                raise AuthorizeError(
                    "temporarily_unavailable",
                    "Too many pending authorization requests.",
                )
            txn_id = secrets.token_urlsafe(24)
            csrf_token = secrets.token_urlsafe(24)
            self._pending_txns[txn_id] = _PendingConsent(
                client_id=client.client_id,
                params=params,
                expires_at=now + _CONSENT_TXN_TTL_SECONDS,
                csrf_token=csrf_token,
            )

        return f"{str(self.base_url).rstrip('/')}/oauth/consent?txn={txn_id}"

    @staticmethod
    def _render_consent_page(
        txn_id: str, txn: _PendingConsent, *, error: str | None = None
    ) -> str:
        escaped_client = html.escape(txn.client_id)
        escaped_redirect = html.escape(str(txn.params.redirect_uri))
        escaped_txn = html.escape(txn_id, quote=True)
        escaped_csrf = html.escape(txn.csrf_token, quote=True)
        scopes = txn.params.scopes or ["mcp"]
        escaped_scopes = html.escape(" ".join(scopes))
        error_html = (
            f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
        )
        return (
            "<!DOCTYPE html>"
            '<html lang="en">'
            "<head>"
            '<meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>LiveRepoMCP OAuth Authorization</title>"
            "<style>"
            "body{font-family:system-ui,-apple-system,sans-serif;background:#f8fafc;"
            "color:#0f172a;margin:0;padding:24px;display:flex;justify-content:center;}"
            "main{background:#fff;border:1px solid #cbd5e1;border-radius:10px;"
            "max-width:480px;width:100%;padding:24px;box-sizing:border-box;}"
            "h1{font-size:1.25rem;margin:0 0 12px;}"
            "dl{margin:16px 0;font-size:0.9rem;}"
            "dt{font-weight:600;color:#475569;margin-top:8px;}"
            "dd{margin:2px 0 0;word-break:break-all;font-family:monospace;}"
            "label{display:block;font-weight:600;margin-top:16px;font-size:0.9rem;}"
            "input[type=password]{width:100%;box-sizing:border-box;padding:10px;"
            "margin-top:6px;border:1px solid #94a3b8;border-radius:6px;font-size:1rem;}"
            ".error{background:#fef2f2;border:1px solid #fca5a5;color:#991b1b;"
            "padding:10px;border-radius:6px;margin:12px 0;font-size:0.9rem;}"
            ".actions{display:flex;gap:12px;margin-top:18px;}"
            "button{flex:1;padding:10px 14px;border:none;border-radius:6px;"
            "font-size:0.95rem;font-weight:600;cursor:pointer;}"
            ".approve{background:#0f766e;color:#fff;}"
            ".deny{background:#e2e8f0;color:#0f172a;}"
            "</style>"
            "</head>"
            "<body>"
            "<main>"
            "<h1>Authorize LiveRepoMCP Access</h1>"
            "<p>Review the client and callback address below, then enter the owner passcode.</p>"
            f"{error_html}"
            "<dl>"
            "<dt>Client ID</dt>"
            f"<dd>{escaped_client}</dd>"
            "<dt>Redirect URI</dt>"
            f"<dd>{escaped_redirect}</dd>"
            "<dt>Scopes</dt>"
            f"<dd>{escaped_scopes}</dd>"
            "</dl>"
            '<form method="post" action="/oauth/consent">'
            f'<input type="hidden" name="txn" value="{escaped_txn}">'
            f'<input type="hidden" name="csrf_token" value="{escaped_csrf}">'
            '<label for="passcode">Owner Passcode</label>'
            '<input id="passcode" type="password" name="passcode" autocomplete="current-password" autofocus>'
            '<div class="actions">'
            '<button type="submit" name="action" value="approve" class="approve">Approve</button>'
            '<button type="submit" name="action" value="deny" class="deny" formnovalidate>Deny</button>'
            "</div>"
            "</form>"
            "</main>"
            "</body>"
            "</html>"
        )

    @staticmethod
    def _render_error_page(title: str, message: str) -> str:
        return (
            "<!DOCTYPE html>"
            '<html lang="en">'
            "<head>"
            '<meta charset="utf-8">'
            f"<title>{html.escape(title)}</title>"
            "<style>body{font-family:system-ui,sans-serif;padding:24px;}</style>"
            "</head>"
            "<body>"
            f"<h1>{html.escape(title)}</h1>"
            f"<p>{html.escape(message)}</p>"
            "</body>"
            "</html>"
        )

    async def _handle_consent(self, request: Request) -> Response:
        if request.method == "GET":
            txn_id = request.query_params.get("txn", "")
            now = time.time()
            with self._lock:
                self._purge_expired_txns_locked(now)
                txn = self._pending_txns.get(txn_id)
            if txn is None:
                return _consent_html_response(
                    self._render_error_page(
                        "Authorization Expired",
                        "This authorization request is invalid or has expired.",
                    ),
                    status_code=400,
                )
            return _consent_html_response(self._render_consent_page(txn_id, txn))

        form = await request.form()
        txn_id = str(form.get("txn") or "").strip()
        csrf_token = str(form.get("csrf_token") or "").strip()
        action = str(form.get("action") or "approve").strip()
        passcode = str(form.get("passcode") or "").strip()

        now = time.time()
        with self._lock:
            self._purge_expired_txns_locked(now)
            txn = self._pending_txns.get(txn_id)
            if txn is None:
                return _consent_html_response(
                    self._render_error_page(
                        "Authorization Expired",
                        "This authorization request is invalid or has expired.",
                    ),
                    status_code=400,
                )
            if not csrf_token or not secrets.compare_digest(csrf_token, txn.csrf_token):
                return _consent_html_response(
                    self._render_error_page(
                        "Invalid Request",
                        "Missing or invalid CSRF token.",
                    ),
                    status_code=403,
                )

            if action == "deny":
                del self._pending_txns[txn_id]
                redirect_params = (
                    {"error": "access_denied", "state": txn.params.state}
                    if txn.params.state
                    else {"error": "access_denied"}
                )
                if not validate_redirect_uri(
                    txn.params.redirect_uri, list(self.allowed_redirect_uris)
                ):
                    return _consent_html_response(
                        self._render_error_page(
                            "Invalid Redirect URI", "Redirect URI is not allowed."
                        ),
                        status_code=400,
                    )
                location = build_client_redirect(
                    str(txn.params.redirect_uri),
                    redirect_params,
                    iss=str(self.issuer_url),
                )
                logger.info(
                    'event="consent_deny" client_id=%s redirect_uri=%s',
                    txn.client_id,
                    _sanitize_uri_for_log(txn.params.redirect_uri),
                )
                return RedirectResponse(
                    url=location,
                    status_code=303,
                    headers={"Cache-Control": "no-store"},
                )

            if action != "approve":
                return _consent_html_response(
                    self._render_error_page("Invalid Action", "Unsupported consent action."),
                    status_code=400,
                )

            if not secrets.compare_digest(
                passcode.encode("utf-8"),
                self._owner_passcode.encode("utf-8"),
            ):
                txn.failed_attempts += 1
                logger.info(
                    'event="consent_invalid_passcode" client_id=%s attempts=%d',
                    txn.client_id,
                    txn.failed_attempts,
                )
                if txn.failed_attempts >= _MAX_FAILED_PASSCODE_ATTEMPTS:
                    del self._pending_txns[txn_id]
                    return _consent_html_response(
                        self._render_error_page(
                            "Authorization Blocked",
                            "Too many failed passcode attempts. Start the authorization flow again.",
                        ),
                        status_code=403,
                    )
                return _consent_html_response(
                    self._render_consent_page(
                        txn_id,
                        txn,
                        error="Invalid owner passcode.",
                    ),
                    status_code=403,
                )

            del self._pending_txns[txn_id]
            if not validate_redirect_uri(
                txn.params.redirect_uri, list(self.allowed_redirect_uris)
            ):
                return _consent_html_response(
                    self._render_error_page(
                        "Invalid Redirect URI", "Redirect URI is not allowed."
                    ),
                    status_code=400,
                )

            code = secrets.token_urlsafe(32)
            scopes = list(txn.params.scopes) if txn.params.scopes else ["mcp"]
            self._auth_codes[code] = AuthorizationCode(
                code=code,
                client_id=txn.client_id,
                redirect_uri=txn.params.redirect_uri,
                redirect_uri_provided_explicitly=txn.params.redirect_uri_provided_explicitly,
                scopes=scopes,
                expires_at=now + self._auth_code_ttl,
                code_challenge=txn.params.code_challenge,
                resource=txn.params.resource,
            )

        logger.info(
            'event="consent_approve" client_id=%s redirect_uri=%s',
            txn.client_id,
            _sanitize_uri_for_log(txn.params.redirect_uri),
        )
        redirect_params = {"code": code}
        if txn.params.state:
            redirect_params["state"] = txn.params.state
        location = build_client_redirect(
            str(txn.params.redirect_uri),
            redirect_params,
            iss=str(self.issuer_url),
        )
        return RedirectResponse(
            url=location,
            status_code=303,
            headers={"Cache-Control": "no-store"},
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._lock:
            auth_code = self._auth_codes.get(authorization_code)
            if auth_code is None:
                return None
            if auth_code.client_id != client.client_id:
                return None
            if auth_code.expires_at < time.time():
                del self._auth_codes[authorization_code]
                return None
            return auth_code

    def _issue_token_pair_locked(
        self,
        *,
        client_id: str,
        scopes: list[str],
        resource: str | None,
    ) -> OAuthToken:
        now = int(time.time())
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        access_hash = _hash_secret(access_token)
        refresh_hash = _hash_secret(refresh_token)

        self._access_tokens[access_hash] = _TokenRecord(
            client_id=client_id,
            scopes=list(scopes),
            expires_at=now + self._access_token_ttl,
            resource=resource,
            paired_hash=refresh_hash,
        )
        self._refresh_tokens[refresh_hash] = _TokenRecord(
            client_id=client_id,
            scopes=list(scopes),
            expires_at=now + _DEFAULT_REFRESH_TOKEN_TTL_SECONDS,
            resource=resource,
            paired_hash=access_hash,
        )
        self._save_state()

        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=self._access_token_ttl,
            refresh_token=refresh_token,
            scope=" ".join(scopes),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if not client.client_id:
            raise TokenError("invalid_client", "Client ID is required.")
        with self._lock:
            stored = self._auth_codes.pop(authorization_code.code, None)
            if stored is None or stored.client_id != client.client_id:
                raise TokenError(
                    "invalid_grant", "Authorization code not found or already used."
                )
            if stored.expires_at < time.time():
                raise TokenError("invalid_grant", "Authorization code has expired.")
            token = self._issue_token_pair_locked(
                client_id=client.client_id,
                scopes=stored.scopes,
                resource=stored.resource,
            )
            logger.info('event="token_exchange" client_id=%s', client.client_id)
            return token

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        token_hash = _hash_secret(refresh_token)
        with self._lock:
            record = self._refresh_tokens.get(token_hash)
            if record is None or record.client_id != client.client_id:
                return None
            if record.expires_at is not None and record.expires_at < time.time():
                self._revoke_hashes_locked(refresh_hash=token_hash)
                return None
            return RefreshToken(
                token=refresh_token,
                client_id=record.client_id,
                scopes=list(record.scopes),
                expires_at=record.expires_at,
                resource=record.resource,
            )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        if not client.client_id:
            raise TokenError("invalid_client", "Client ID is required.")
        token_hash = _hash_secret(refresh_token.token)
        with self._lock:
            record = self._refresh_tokens.get(token_hash)
            if record is None or record.client_id != client.client_id:
                raise TokenError("invalid_grant", "Refresh token not found.")
            if record.expires_at is not None and record.expires_at < time.time():
                self._revoke_hashes_locked(refresh_hash=token_hash)
                raise TokenError("invalid_grant", "Refresh token has expired.")
            if not set(scopes).issubset(set(record.scopes)):
                raise TokenError(
                    "invalid_scope",
                    "Requested scopes exceed those authorized by the refresh token.",
                )

            self._revoke_hashes_locked(refresh_hash=token_hash, save=False)
            return self._issue_token_pair_locked(
                client_id=client.client_id,
                scopes=scopes or list(record.scopes),
                resource=record.resource,
            )

    async def load_access_token(self, token: str) -> AccessToken | None:
        token_hash = _hash_secret(token)
        with self._lock:
            record = self._access_tokens.get(token_hash)
            if record is None:
                return None
            if record.expires_at is not None and record.expires_at < time.time():
                del self._access_tokens[token_hash]
                if record.paired_hash and record.paired_hash in self._refresh_tokens:
                    self._refresh_tokens[record.paired_hash].paired_hash = None
                self._save_state()
                return None
            return AccessToken(
                token=token,
                client_id=record.client_id,
                scopes=list(record.scopes),
                expires_at=record.expires_at,
                resource=record.resource,
            )

    def _revoke_hashes_locked(
        self,
        *,
        access_hash: str | None = None,
        refresh_hash: str | None = None,
        save: bool = True,
    ) -> None:
        changed = False
        if access_hash is not None:
            record = self._access_tokens.pop(access_hash, None)
            if record is not None:
                changed = True
                if record.paired_hash is not None:
                    self._refresh_tokens.pop(record.paired_hash, None)
        if refresh_hash is not None:
            record = self._refresh_tokens.pop(refresh_hash, None)
            if record is not None:
                changed = True
                if record.paired_hash is not None:
                    self._access_tokens.pop(record.paired_hash, None)
        if changed and save:
            self._save_state()

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        token_hash = _hash_secret(token.token)
        with self._lock:
            if isinstance(token, AccessToken):
                self._revoke_hashes_locked(access_hash=token_hash)
            elif isinstance(token, RefreshToken):
                self._revoke_hashes_locked(refresh_hash=token_hash)

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        routes = super().get_routes(mcp_path)
        assert self.base_url is not None
        assert self.issuer_url is not None

        authenticator = _LiveRepoClientAuthenticator(self)
        authorize_handler = _LiveRepoAuthorizationHandler(
            provider=self,
            base_url=self.base_url,
            issuer_url=self.issuer_url,
        )
        token_handler = TokenHandler(provider=self, client_authenticator=authenticator)
        revocation_handler = RevocationHandler(
            provider=self, client_authenticator=authenticator
        )

        custom_routes: list[Route] = []
        metadata_route: Route | None = None
        protected_resource_route: Route | None = None
        seen_paths: set[str] = set()

        for route in routes:
            if not isinstance(route, Route):
                custom_routes.append(route)
                continue

            if route.path == "/.well-known/oauth-authorization-server":
                metadata = build_metadata(
                    self.base_url,
                    self.service_documentation_url,
                    self.client_registration_options or ClientRegistrationOptions(),
                    self.revocation_options or RevocationOptions(),
                )
                metadata.issuer = self.issuer_url
                metadata.authorization_response_iss_parameter_supported = True
                metadata.token_endpoint_auth_methods_supported = [
                    "client_secret_post",
                    "client_secret_basic",
                    "none",
                ]
                metadata_route = Route(
                    path=route.path,
                    endpoint=cors_middleware(
                        MetadataHandler(metadata).handle, ["GET", "OPTIONS"]
                    ),
                    methods=route.methods or ["GET", "OPTIONS"],
                    name=route.name,
                    include_in_schema=route.include_in_schema,
                )
                custom_routes.append(metadata_route)
                seen_paths.add(route.path)
            elif route.path == "/authorize":
                custom_routes.append(
                    Route(
                        path="/authorize",
                        endpoint=authorize_handler.handle,
                        methods=["GET", "POST"],
                    )
                )
                seen_paths.add("/authorize")
            elif route.path == "/token":
                custom_routes.append(
                    Route(
                        path="/token",
                        endpoint=cors_middleware(
                            token_handler.handle, ["POST", "OPTIONS"]
                        ),
                        methods=["POST", "OPTIONS"],
                    )
                )
                seen_paths.add("/token")
            elif route.path == "/revoke":
                custom_routes.append(
                    Route(
                        path="/revoke",
                        endpoint=cors_middleware(
                            revocation_handler.handle, ["POST", "OPTIONS"]
                        ),
                        methods=["POST", "OPTIONS"],
                    )
                )
                seen_paths.add("/revoke")
            else:
                if route.path.startswith("/.well-known/oauth-protected-resource"):
                    protected_resource_route = route
                custom_routes.append(route)
                seen_paths.add(route.path)

        if (
            metadata_route is not None
            and "/.well-known/openid-configuration" not in seen_paths
        ):
            custom_routes.append(
                Route(
                    path="/.well-known/openid-configuration",
                    endpoint=metadata_route.endpoint,
                    methods=metadata_route.methods,
                )
            )

        if (
            protected_resource_route is not None
            and "/.well-known/oauth-protected-resource" not in seen_paths
        ):
            custom_routes.append(
                Route(
                    path="/.well-known/oauth-protected-resource",
                    endpoint=protected_resource_route.endpoint,
                    methods=protected_resource_route.methods,
                )
            )

        custom_routes.append(
            Route(
                path="/oauth/consent",
                endpoint=self._handle_consent,
                methods=["GET", "POST"],
            )
        )
        return custom_routes

    def get_well_known_routes(self, mcp_path: str | None = None) -> list[Route]:
        deduped: list[Route] = []
        seen: set[tuple[str, tuple[str, ...]]] = set()
        for route in super().get_well_known_routes(mcp_path):
            key = (route.path, tuple(sorted(route.methods or [])))
            if key not in seen:
                seen.add(key)
                deduped.append(route)
        return deduped
