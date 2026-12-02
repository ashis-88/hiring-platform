"""Partner credentials: versioned secrets, OAuth2 client credentials and zero-downtime rotation.

Secrets are referenced by name and read through the existing
:class:`~hiring_platform.security.secrets.SecretProviderPort` (locally
``HIRING_PLATFORM_SECRET_<NAME>``). A credential secret is named ``{template}-v{version}``; the
template may contain ``{tenant_id}`` because job-board credentials are tenant-held (LD-19).

The value is either the bare API key, or a JSON object::

    {"api_key": "...", "expires_at": "2026-12-31T00:00:00Z"}
    {"client_id": "...", "client_secret": "...", "expires_at": "2026-12-31T00:00:00Z"}

``expires_at`` is optional; when present it is what operator health reports as credential expiry.

Rotation: settings name a ``current`` and an optional ``next`` version. Calls use the current
version; when the partner rejects it (401/403) and a next version is configured, the call is
repeated once with the next version, and that tenant keeps using the next version from then on.
So the operator can stage the next secret, rotate on the partner side, and only then promote the
version in configuration, with no failed calls in between.

OAuth2 follows LinkedIn's published 2-legged flow (client credentials, form-encoded
``grant_type``, ``client_id`` and ``client_secret``; ``expires_in`` may be a string):
https://learn.microsoft.com/en-us/linkedin/shared/authentication/client-credentials-flow
"""

import asyncio
import base64
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx

from hiring_platform.connectors.contract import AuthSpec
from hiring_platform.security.secrets import (
    SecretNotFoundError,
    SecretProviderPort,
    validate_secret_name,
)
from hiring_platform.sourcing.errors import (
    ProviderAuthError,
    ProviderQuotaError,
    ProviderUnavailableError,
)


@dataclass(frozen=True, slots=True)
class CredentialVersions:
    current: int
    next: int | None = None

    def ordered(self, preferred: int | None = None) -> tuple[int, ...]:
        versions = [self.current] if self.next is None else [self.current, self.next]
        if preferred is not None and preferred in versions:
            versions.remove(preferred)
            versions.insert(0, preferred)
        return tuple(versions)


@dataclass(frozen=True, slots=True)
class ResolvedCredential:
    version: int
    api_key: str | None
    client_id: str | None
    client_secret: str | None
    expires_at: datetime | None

    def __repr__(self) -> str:
        return f"ResolvedCredential(version={self.version}, ****)"


def secret_name_for(template: str, tenant_id: UUID | str, version: int) -> str:
    return validate_secret_name(f"{template.format(tenant_id=tenant_id)}-v{version}")


def _parse_expiry(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def parse_credential(raw: str, *, version: int, kind: str) -> ResolvedCredential:
    text = raw.strip()
    document: dict[str, Any] = {}
    if text.startswith("{"):
        try:
            loaded = json.loads(text)
        except json.JSONDecodeError:
            raise ProviderAuthError(
                "credential secret is not valid JSON", code="credential_invalid"
            ) from None
        if not isinstance(loaded, dict):
            raise ProviderAuthError("credential secret is not an object", code="credential_invalid")
        document = loaded
    elif kind == "api_key":
        document = {"api_key": text}
    else:
        raise ProviderAuthError(
            "an OAuth2 credential secret must be a JSON object", code="credential_invalid"
        )

    def field(name: str) -> str | None:
        value = document.get(name)
        return value if isinstance(value, str) and value else None

    credential = ResolvedCredential(
        version=version,
        api_key=field("api_key"),
        client_id=field("client_id"),
        client_secret=field("client_secret"),
        expires_at=_parse_expiry(document.get("expires_at")),
    )
    if kind == "api_key" and credential.api_key is None:
        raise ProviderAuthError("credential secret has no api_key", code="credential_invalid")
    if kind == "oauth2_client_credentials" and not (
        credential.client_id and credential.client_secret
    ):
        raise ProviderAuthError(
            "credential secret needs client_id and client_secret", code="credential_invalid"
        )
    return credential


@dataclass(slots=True)
class _Token:
    value: str
    expires_at: datetime


class PartnerAuthenticator:
    """Builds the auth headers for one partner contract, per tenant and credential version."""

    def __init__(
        self,
        *,
        provider: str,
        spec: AuthSpec,
        secrets: SecretProviderPort,
        secret_template: str,
        versions: CredentialVersions,
        client: httpx.AsyncClient,
    ) -> None:
        self._provider = provider
        self._spec = spec
        self._secrets = secrets
        self._template = secret_template
        self.versions = versions
        self._client = client
        self._tokens: dict[tuple[UUID, int], _Token] = {}
        self._locks: dict[tuple[UUID, int], asyncio.Lock] = {}
        #: Tenants whose current credential was rejected while the next one worked.
        self._preferred: dict[UUID, int] = {}

    def attempt_order(self, tenant_id: UUID) -> tuple[int, ...]:
        return self.versions.ordered(self._preferred.get(tenant_id))

    def mark_working(self, tenant_id: UUID, version: int) -> None:
        if version != self.versions.current:
            self._preferred[tenant_id] = version
        else:
            self._preferred.pop(tenant_id, None)

    def rotation_pending(self, tenant_id: UUID) -> bool:
        """The tenant runs on the next version: promote it in configuration."""

        return self._preferred.get(tenant_id, self.versions.current) != self.versions.current

    def credential(self, tenant_id: UUID, version: int) -> ResolvedCredential:
        name = secret_name_for(self._template, tenant_id, version)
        try:
            raw = self._secrets.get(name).reveal()
        except SecretNotFoundError:
            raise ProviderAuthError(
                f"{self._provider} credential version {version} is not configured",
                code="credential_missing",
            ) from None
        return parse_credential(raw, version=version, kind=self._spec.kind)

    def invalidate(self, tenant_id: UUID, version: int) -> None:
        self._tokens.pop((tenant_id, version), None)

    def token_expires_at(self, tenant_id: UUID, version: int) -> datetime | None:
        token = self._tokens.get((tenant_id, version))
        return token.expires_at if token else None

    async def headers(
        self, tenant_id: UUID, version: int
    ) -> tuple[dict[str, str], datetime | None]:
        """Auth headers and the credential's own expiry (``expires_at`` in the secret)."""

        credential = self.credential(tenant_id, version)
        if self._spec.kind == "api_key":
            assert credential.api_key is not None
            return (
                {self._spec.api_key_header: f"{self._spec.api_key_prefix}{credential.api_key}"},
                credential.expires_at,
            )
        token = await self._token(tenant_id, credential)
        return {"Authorization": f"Bearer {token}"}, credential.expires_at

    async def _token(self, tenant_id: UUID, credential: ResolvedCredential) -> str:
        key = (tenant_id, credential.version)
        skew = timedelta(seconds=self._spec.token_refresh_skew_seconds)
        cached = self._tokens.get(key)
        if cached is not None and cached.expires_at - skew > datetime.now(UTC):
            return cached.value
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._tokens.get(key)
            if cached is not None and cached.expires_at - skew > datetime.now(UTC):
                return cached.value
            token = await self._fetch_token(credential)
            self._tokens[key] = token
            return token.value

    async def _fetch_token(self, credential: ResolvedCredential) -> _Token:
        assert self._spec.token_url is not None  # validated by AuthSpec
        assert credential.client_id is not None and credential.client_secret is not None
        form: dict[str, str] = {"grant_type": "client_credentials"}
        if self._spec.scopes:
            form["scope"] = " ".join(self._spec.scopes)
        headers = {"Accept": "application/json"}
        if self._spec.client_auth == "client_secret_basic":
            pair = f"{credential.client_id}:{credential.client_secret}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(pair).decode("ascii")
        else:
            form["client_id"] = credential.client_id
            form["client_secret"] = credential.client_secret
        try:
            response = await self._client.post(self._spec.token_url, data=form, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise ProviderUnavailableError(
                f"{self._provider} token endpoint unreachable", code="token_unreachable"
            ) from exc
        status = response.status_code
        if status in (400, 401, 403):
            raise ProviderAuthError(
                f"{self._provider} token endpoint rejected the client ({status})",
                code="token_rejected",
            )
        if status == 429:
            raise ProviderQuotaError(
                f"{self._provider} token endpoint throttled", code="token_throttled"
            )
        if status >= 300:
            raise ProviderUnavailableError(
                f"{self._provider} token endpoint returned {status}", code=f"token_http_{status}"
            )
        try:
            body = response.json()
        except ValueError:
            raise ProviderUnavailableError(
                f"{self._provider} token response is not JSON", code="token_malformed"
            ) from None
        value = body.get("access_token") if isinstance(body, dict) else None
        expires_in = body.get("expires_in") if isinstance(body, dict) else None
        if isinstance(expires_in, str) and expires_in.isdigit():
            expires_in = int(expires_in)
        if not isinstance(value, str) or not value or not isinstance(expires_in, int):
            raise ProviderUnavailableError(
                f"{self._provider} token response is incomplete", code="token_malformed"
            )
        return _Token(value=value, expires_at=datetime.now(UTC) + timedelta(seconds=expires_in))
