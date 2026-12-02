"""Workload identity: OAuth2 client-credentials tokens between internal services (V2 task 4.1).

This module is kept identical in the Hiring Platform, the Candidate Engagement (Outreach) service
and the Interview Execution (Agent) service so the three agree on one verification rule. The design
and the rollout runbook live in the AI HRMS repository, ``docs/workload-identity.md``.

Replaces cross-service static API keys (P5-REQ-002 criterion 2, ADR-0008 boundary rule 2). Each
service is a distinct OAuth2 client of the platform identity provider and obtains short-lived JWT
access tokens with the client-credentials grant (RFC 6749 section 4.4). A receiving service checks:

* the signature, against the provider's JWKS (cached, refreshed on an unknown ``kid`` so a signing
  key rotation needs no restart). Only asymmetric algorithms are accepted, so a JWKS can never be
  used as an HMAC secret and ``alg: none`` is impossible;
* ``iss`` equals the configured issuer and ``aud`` contains this service's own audience;
* ``exp``, ``nbf`` and ``iat`` with a bounded clock skew, and a bounded total token lifetime;
* the calling client (``azp`` or ``client_id``) is on this service's allowlist;
* ``cred_ver`` (credential version) is at least the minimum this service accepts for that client,
  which is how a rotated or revoked credential stops working without waiting for token expiry;
* the route's required ``scope`` values, intersected with the scopes this client may hold here;
* tenant binding. A tenant-bound client carries ``tenant_id``; a multi-tenant client carries
  ``allowed_tenants`` and names one of them per request. A workload can never act for a tenant
  outside its signed grant, and a request with no resolvable tenant is refused for tenant data.

Every rejection is reported to a :class:`WorkloadAuditSink` with a closed reason code. Tokens are
never logged, put in exception messages or returned in a ``repr``.

``WORKLOAD_AUTH_MODE`` drives migration: ``static`` (legacy keys only), ``dual`` (tokens preferred,
static keys still accepted and audited on every use) and ``oauth2`` (tokens only). Production-like
environments refuse ``static``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol, cast
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx
import jwt

logger = logging.getLogger(__name__)

WorkloadAuthMode = Literal["static", "dual", "oauth2"]
WORKLOAD_AUTH_MODES: tuple[WorkloadAuthMode, ...] = ("static", "dual", "oauth2")
ClientAuthMethod = Literal["client_secret_basic", "client_secret_post", "private_key_jwt"]

# The per-request tenant selector for multi-tenant clients. It is only ever a *selector within the
# signed grant*: a value outside the token's ``allowed_tenants`` is rejected, so naming a tenant
# here confers nothing the token did not already grant.
TENANT_HEADER = "x-workload-tenant"

# Asymmetric only. HS256 would let anyone holding the JWKS (which is public) forge tokens.
ALLOWED_ALGORITHMS: frozenset[str] = frozenset({"RS256", "PS256", "ES256"})

_MAX_TOKEN_CHARS = 8192
_CLIENT_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"


class WorkloadIdentityConfigurationError(RuntimeError):
    """Workload identity is misconfigured. Messages never contain secret values."""


def require_workload_auth_mode(
    mode: str, *, environment: str, production_like: Iterable[str]
) -> WorkloadAuthMode:
    """Validate ``WORKLOAD_AUTH_MODE``; production-like environments refuse ``static``."""

    if mode not in WORKLOAD_AUTH_MODES:
        raise WorkloadIdentityConfigurationError(
            f"WORKLOAD_AUTH_MODE must be one of {', '.join(WORKLOAD_AUTH_MODES)}"
        )
    if mode == "static" and environment in frozenset(production_like):
        raise WorkloadIdentityConfigurationError(
            f"WORKLOAD_AUTH_MODE=static is refused in {environment}: use dual or oauth2"
        )
    return cast(WorkloadAuthMode, mode)


# --------------------------------------------------------------------------- tenant context


_ACTING_TENANT: ContextVar[UUID | None] = ContextVar("workload_acting_tenant", default=None)


@contextmanager
def acting_for_tenant(tenant_id: UUID) -> Iterator[None]:
    """Mark the tenant the current unit of work acts for, so outbound calls can name it."""

    token = _ACTING_TENANT.set(tenant_id)
    try:
        yield
    finally:
        _ACTING_TENANT.reset(token)


def acting_tenant() -> UUID | None:
    return _ACTING_TENANT.get()


# --------------------------------------------------------------------------- rejection and audit


class RejectionReason(StrEnum):
    TOKEN_MISSING = "token_missing"
    TOKEN_MALFORMED = "token_malformed"
    ALGORITHM_NOT_ALLOWED = "algorithm_not_allowed"
    SIGNING_KEY_UNKNOWN = "signing_key_unknown"
    JWKS_UNAVAILABLE = "jwks_unavailable"
    SIGNATURE_INVALID = "signature_invalid"
    ISSUER_MISMATCH = "issuer_mismatch"
    AUDIENCE_MISMATCH = "audience_mismatch"
    TOKEN_EXPIRED = "token_expired"
    TOKEN_NOT_YET_VALID = "token_not_yet_valid"
    ISSUED_AT_INVALID = "issued_at_invalid"
    LIFETIME_EXCEEDED = "lifetime_exceeded"
    CLIENT_NOT_ALLOWED = "client_not_allowed"
    CREDENTIAL_VERSION_REJECTED = "credential_version_rejected"
    SCOPE_MISSING = "scope_missing"
    TENANT_UNBOUND = "tenant_unbound"
    TENANT_NOT_GRANTED = "tenant_not_granted"
    STATIC_CREDENTIAL_REFUSED = "static_credential_refused"


class WorkloadTokenRejected(Exception):
    """A presented workload token was refused. ``reason`` is safe to log; callers must still answer
    with one generic 401/403, because telling a caller *why* is an oracle."""

    def __init__(self, reason: RejectionReason, *, client_id: str | None = None) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.client_id = client_id


class WorkloadAuditSink(Protocol):
    """Where workload-authentication evidence goes. Implementations must not raise."""

    def token_rejected(
        self,
        *,
        reason: RejectionReason,
        audience: str,
        client_id: str | None,
        route: str | None,
        correlation_id: str | None,
    ) -> None: ...

    def static_credential_used(
        self, *, audience: str, route: str | None, correlation_id: str | None
    ) -> None: ...

    def static_fallback_used(self, *, audience: str, reason: str) -> None: ...


class LoggingWorkloadAuditSink:
    """Structured log events. The deployment's log pipeline forwards ``workload_auth.*`` events to
    the security audit store; none of them carries a credential."""

    def __init__(self, service: str, *, sink_logger: logging.Logger | None = None) -> None:
        self._service = service
        self._logger = sink_logger or logger

    def token_rejected(
        self,
        *,
        reason: RejectionReason,
        audience: str,
        client_id: str | None,
        route: str | None,
        correlation_id: str | None,
    ) -> None:
        self._logger.warning(
            "workload_auth.token_rejected",
            extra={
                "audit_event": "workload_auth.token_rejected",
                "service": self._service,
                "reason_code": reason.value,
                "audience": audience,
                "client_id": client_id,
                "route": route,
                "correlation_id": correlation_id,
            },
        )

    def static_credential_used(
        self, *, audience: str, route: str | None, correlation_id: str | None
    ) -> None:
        self._logger.warning(
            "workload_auth.static_credential_used",
            extra={
                "audit_event": "workload_auth.static_credential_used",
                "service": self._service,
                "audience": audience,
                "route": route,
                "correlation_id": correlation_id,
            },
        )

    def static_fallback_used(self, *, audience: str, reason: str) -> None:
        self._logger.warning(
            "workload_auth.static_fallback_used",
            extra={
                "audit_event": "workload_auth.static_fallback_used",
                "service": self._service,
                "audience": audience,
                "reason_code": reason,
            },
        )


# --------------------------------------------------------------------------- verifier


@dataclass(frozen=True, slots=True)
class AllowedClient:
    """One calling workload this service accepts, and what it may do here."""

    client_id: str
    min_credential_version: int
    scopes: frozenset[str]


def parse_allowed_clients(raw: str | Mapping[str, Any] | None) -> dict[str, AllowedClient]:
    """Parse ``{"<client_id>": {"min_credential_version": 1, "scopes": ["..."]}}``."""

    if raw is None or raw == "":
        return {}
    document: Any = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(document, Mapping):
        raise WorkloadIdentityConfigurationError("allowed clients must be a JSON object")
    clients: dict[str, AllowedClient] = {}
    for client_id, entry in document.items():
        if not isinstance(client_id, str) or not client_id or not isinstance(entry, Mapping):
            raise WorkloadIdentityConfigurationError("allowed clients entries are id -> object")
        version = entry.get("min_credential_version", 1)
        scopes = entry.get("scopes", ())
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise WorkloadIdentityConfigurationError(
                f"allowed client {client_id!r}: min_credential_version must be an integer >= 1"
            )
        if isinstance(scopes, str) or not all(isinstance(s, str) and s for s in scopes):
            raise WorkloadIdentityConfigurationError(
                f"allowed client {client_id!r}: scopes must be a list of strings"
            )
        clients[client_id] = AllowedClient(client_id, version, frozenset(scopes))
    return clients


@dataclass(frozen=True, slots=True)
class VerifierSettings:
    issuer: str
    jwks_url: str
    audience: str
    allowed_clients: Mapping[str, AllowedClient]
    leeway_seconds: int = 60
    max_token_lifetime_seconds: int = 3600
    jwks_cache_seconds: int = 300
    jwks_min_refresh_seconds: int = 30
    # Keys already fetched stay usable this long while the JWKS endpoint is unreachable. Beyond it
    # verification fails closed: an unverifiable token is not an authenticated one (ADR-0005).
    jwks_max_stale_seconds: int = 3600
    tenant_claim: str = "tenant_id"
    allowed_tenants_claim: str = "allowed_tenants"
    credential_version_claim: str = "cred_ver"

    def __post_init__(self) -> None:
        if not self.issuer or not self.jwks_url or not self.audience:
            raise WorkloadIdentityConfigurationError(
                "workload verification needs an issuer, a JWKS URL and an audience"
            )
        if not 0 <= self.leeway_seconds <= 300:
            raise WorkloadIdentityConfigurationError("leeway_seconds must be between 0 and 300")
        if not 60 <= self.max_token_lifetime_seconds <= 86_400:
            raise WorkloadIdentityConfigurationError(
                "max_token_lifetime_seconds must be between 60 and 86400"
            )


@dataclass(frozen=True, slots=True)
class WorkloadPrincipal:
    """An authenticated calling workload. ``tenant_id`` is the resolved tenant for this request."""

    client_id: str
    subject: str
    scopes: frozenset[str]
    credential_version: int
    tenant_id: UUID | None
    allowed_tenants: frozenset[UUID]
    token_id: str | None
    expires_at: int

    @property
    def actor(self) -> str:
        """Audit actor label. Never the token."""

        return f"workload:{self.client_id}"


class JwksCache:
    """The identity provider's signing keys, cached and refreshed on an unknown ``kid``."""

    def __init__(
        self,
        url: str,
        *,
        http: httpx.AsyncClient,
        cache_seconds: int = 300,
        min_refresh_seconds: int = 30,
        max_stale_seconds: int = 3600,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url = url
        self._http = http
        self._cache_seconds = cache_seconds
        self._min_refresh_seconds = min_refresh_seconds
        self._max_stale_seconds = max_stale_seconds
        self._clock = clock
        self._keys: dict[str, tuple[str, Any]] = {}
        self._fetched_at: float | None = None
        self._attempted_at: float | None = None
        self._lock = asyncio.Lock()

    async def key_for(self, kid: str, alg: str) -> Any:
        keys = await self._current(force=False)
        entry = keys.get(kid)
        if entry is None and self._may_force_refresh():
            # An unknown kid is what a signing-key rotation looks like from here.
            keys = await self._current(force=True)
            entry = keys.get(kid)
        if entry is None:
            raise WorkloadTokenRejected(RejectionReason.SIGNING_KEY_UNKNOWN)
        key_alg, key = entry
        if key_alg and key_alg != alg:
            raise WorkloadTokenRejected(RejectionReason.ALGORITHM_NOT_ALLOWED)
        return key

    async def probe(self) -> None:
        await self._current(force=True)
        if not self._keys:
            raise WorkloadIdentityConfigurationError("the JWKS has no usable signing keys")

    def _may_force_refresh(self) -> bool:
        if self._attempted_at is None:
            return True
        return self._clock() - self._attempted_at >= self._min_refresh_seconds

    async def _current(self, *, force: bool) -> dict[str, tuple[str, Any]]:
        if not force and self._fresh():
            return self._keys
        async with self._lock:
            if not force and self._fresh():
                return self._keys
            if force and not self._may_force_refresh():
                return self._keys
            self._attempted_at = self._clock()
            try:
                self._keys = await self._fetch()
                self._fetched_at = self._clock()
            except Exception as exc:  # noqa: BLE001 - every failure has the same meaning
                logger.warning(
                    "workload_auth.jwks_fetch_failed",
                    extra={"exception_type": type(exc).__name__},
                )
                if not self._usable_stale():
                    raise WorkloadTokenRejected(RejectionReason.JWKS_UNAVAILABLE) from None
            return self._keys

    def _fresh(self) -> bool:
        return (
            self._fetched_at is not None
            and self._clock() - self._fetched_at < self._cache_seconds
        )

    def _usable_stale(self) -> bool:
        return (
            bool(self._keys)
            and self._fetched_at is not None
            and self._clock() - self._fetched_at < self._max_stale_seconds
        )

    async def _fetch(self) -> dict[str, tuple[str, Any]]:
        response = await self._http.get(self._url, headers={"Accept": "application/json"})
        if response.status_code != 200:
            raise WorkloadIdentityConfigurationError(f"JWKS answered {response.status_code}")
        document = response.json()
        entries = document.get("keys") if isinstance(document, dict) else None
        if not isinstance(entries, list):
            raise WorkloadIdentityConfigurationError("JWKS document has no keys array")
        keys: dict[str, tuple[str, Any]] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            kid = entry.get("kid")
            if not isinstance(kid, str) or entry.get("use", "sig") != "sig":
                continue
            if entry.get("kty") not in ("RSA", "EC"):
                continue
            alg = entry.get("alg") if isinstance(entry.get("alg"), str) else ""
            if alg and alg not in ALLOWED_ALGORITHMS:
                continue
            try:
                keys[kid] = (alg, jwt.PyJWK(entry).key)
            except jwt.PyJWTError:
                continue
        return keys


class WorkloadTokenVerifier:
    """Verifies inbound workload access tokens for one receiving service (one audience)."""

    def __init__(
        self,
        settings: VerifierSettings,
        *,
        jwks: JwksCache,
        audit: WorkloadAuditSink,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._jwks = jwks
        self._audit = audit
        self._clock = clock
        logger.info(
            "workload_auth.credential_policy_loaded",
            extra={
                "audit_event": "workload_auth.credential_policy_loaded",
                "audience": settings.audience,
                "min_credential_versions": {
                    client.client_id: client.min_credential_version
                    for client in settings.allowed_clients.values()
                },
            },
        )

    @property
    def audience(self) -> str:
        return self._settings.audience

    async def probe(self) -> None:
        await self._jwks.probe()

    def record_static_use(self, *, route: str | None, correlation_id: str | None) -> None:
        self._audit.static_credential_used(
            audience=self._settings.audience, route=route, correlation_id=correlation_id
        )

    def record_rejection(
        self,
        reason: RejectionReason,
        *,
        route: str | None,
        correlation_id: str | None,
        client_id: str | None = None,
    ) -> None:
        self._audit.token_rejected(
            reason=reason,
            audience=self._settings.audience,
            client_id=client_id,
            route=route,
            correlation_id=correlation_id,
        )

    async def verify(
        self,
        token: str | None,
        *,
        required_scopes: Iterable[str],
        requested_tenant: UUID | str | None = None,
        tenant_required: bool = True,
        route: str | None = None,
        correlation_id: str | None = None,
    ) -> WorkloadPrincipal:
        """Return the verified principal or raise :class:`WorkloadTokenRejected` (audited)."""

        try:
            return await self._verify(
                token,
                required_scopes=frozenset(required_scopes),
                requested_tenant=requested_tenant,
                tenant_required=tenant_required,
            )
        except WorkloadTokenRejected as exc:
            self.record_rejection(
                exc.reason, route=route, correlation_id=correlation_id, client_id=exc.client_id
            )
            raise

    async def _verify(
        self,
        token: str | None,
        *,
        required_scopes: frozenset[str],
        requested_tenant: UUID | str | None,
        tenant_required: bool,
    ) -> WorkloadPrincipal:
        settings = self._settings
        if not token:
            raise WorkloadTokenRejected(RejectionReason.TOKEN_MISSING)
        if len(token) > _MAX_TOKEN_CHARS or token.count(".") != 2:
            raise WorkloadTokenRejected(RejectionReason.TOKEN_MALFORMED)
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise WorkloadTokenRejected(RejectionReason.TOKEN_MALFORMED) from None
        alg = header.get("alg")
        if not isinstance(alg, str) or alg not in ALLOWED_ALGORITHMS:
            raise WorkloadTokenRejected(RejectionReason.ALGORITHM_NOT_ALLOWED)
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise WorkloadTokenRejected(RejectionReason.TOKEN_MALFORMED)
        key = await self._jwks.key_for(kid, alg)

        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key,
                algorithms=[alg],
                audience=settings.audience,
                issuer=settings.issuer,
                leeway=settings.leeway_seconds,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
        except jwt.ExpiredSignatureError:
            raise WorkloadTokenRejected(RejectionReason.TOKEN_EXPIRED) from None
        except jwt.ImmatureSignatureError:
            raise WorkloadTokenRejected(RejectionReason.TOKEN_NOT_YET_VALID) from None
        except jwt.InvalidAudienceError:
            raise WorkloadTokenRejected(RejectionReason.AUDIENCE_MISMATCH) from None
        except jwt.InvalidIssuerError:
            raise WorkloadTokenRejected(RejectionReason.ISSUER_MISMATCH) from None
        except jwt.InvalidSignatureError:
            raise WorkloadTokenRejected(RejectionReason.SIGNATURE_INVALID) from None
        except jwt.InvalidIssuedAtError:
            raise WorkloadTokenRejected(RejectionReason.ISSUED_AT_INVALID) from None
        except jwt.PyJWTError:
            raise WorkloadTokenRejected(RejectionReason.TOKEN_MALFORMED) from None

        now = self._clock()
        issued_at = _int_claim(claims.get("iat"))
        expires_at = _int_claim(claims.get("exp"))
        if issued_at is None or expires_at is None:
            raise WorkloadTokenRejected(RejectionReason.TOKEN_MALFORMED)
        if issued_at > now + settings.leeway_seconds:
            raise WorkloadTokenRejected(RejectionReason.ISSUED_AT_INVALID)
        if expires_at - issued_at > settings.max_token_lifetime_seconds:
            raise WorkloadTokenRejected(RejectionReason.LIFETIME_EXCEEDED)

        azp = claims.get("azp")
        client_claim = claims.get("client_id")
        client_id = azp if isinstance(azp, str) and azp else client_claim
        if not isinstance(client_id, str) or not client_id:
            raise WorkloadTokenRejected(RejectionReason.CLIENT_NOT_ALLOWED)
        if isinstance(client_claim, str) and client_claim and client_claim != client_id:
            raise WorkloadTokenRejected(RejectionReason.CLIENT_NOT_ALLOWED, client_id=client_id)
        allowed = settings.allowed_clients.get(client_id)
        if allowed is None:
            raise WorkloadTokenRejected(RejectionReason.CLIENT_NOT_ALLOWED, client_id=client_id)

        version = _int_claim(claims.get(settings.credential_version_claim))
        if version is None or version < allowed.min_credential_version:
            raise WorkloadTokenRejected(
                RejectionReason.CREDENTIAL_VERSION_REJECTED, client_id=client_id
            )

        raw_scope = claims.get("scope", "")
        presented = frozenset(raw_scope.split()) if isinstance(raw_scope, str) else frozenset()
        granted = presented & allowed.scopes
        if not required_scopes <= granted:
            raise WorkloadTokenRejected(RejectionReason.SCOPE_MISSING, client_id=client_id)

        bound_tenant = _uuid_claim(claims.get(settings.tenant_claim), client_id)
        allowed_tenants = _uuid_list_claim(claims.get(settings.allowed_tenants_claim), client_id)
        tenant = _resolve_tenant(
            bound_tenant, allowed_tenants, requested_tenant, client_id=client_id
        )
        if tenant is None and tenant_required:
            raise WorkloadTokenRejected(RejectionReason.TENANT_UNBOUND, client_id=client_id)

        subject = claims.get("sub")
        token_id = claims.get("jti")
        return WorkloadPrincipal(
            client_id=client_id,
            subject=subject if isinstance(subject, str) else client_id,
            scopes=granted,
            credential_version=version,
            tenant_id=tenant,
            allowed_tenants=allowed_tenants | ({bound_tenant} if bound_tenant else set()),
            token_id=token_id if isinstance(token_id, str) else None,
            expires_at=expires_at,
        )


def _int_claim(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _uuid_claim(value: object, client_id: str) -> UUID | None:
    if value is None or value == "":
        return None
    try:
        return UUID(str(value))
    except ValueError:
        raise WorkloadTokenRejected(RejectionReason.TOKEN_MALFORMED, client_id=client_id) from None


def _uuid_list_claim(value: object, client_id: str) -> frozenset[UUID]:
    if value is None or value == "":
        return frozenset()
    if isinstance(value, str):
        # Some providers emit a JSON-typed hardcoded claim as a string.
        try:
            value = json.loads(value) if value.startswith("[") else value.split()
        except ValueError:
            raise WorkloadTokenRejected(
                RejectionReason.TOKEN_MALFORMED, client_id=client_id
            ) from None
    if not isinstance(value, list):
        raise WorkloadTokenRejected(RejectionReason.TOKEN_MALFORMED, client_id=client_id)
    try:
        return frozenset(UUID(str(item)) for item in value)
    except ValueError:
        raise WorkloadTokenRejected(RejectionReason.TOKEN_MALFORMED, client_id=client_id) from None


def _resolve_tenant(
    bound: UUID | None,
    allowed: frozenset[UUID],
    requested: UUID | str | None,
    *,
    client_id: str,
) -> UUID | None:
    wanted: UUID | None
    if requested is None or requested == "":
        wanted = None
    else:
        try:
            wanted = requested if isinstance(requested, UUID) else UUID(str(requested))
        except ValueError:
            raise WorkloadTokenRejected(
                RejectionReason.TENANT_NOT_GRANTED, client_id=client_id
            ) from None
    if bound is not None:
        if wanted is not None and wanted != bound:
            raise WorkloadTokenRejected(RejectionReason.TENANT_NOT_GRANTED, client_id=client_id)
        return bound
    if wanted is None:
        return None
    if wanted not in allowed:
        raise WorkloadTokenRejected(RejectionReason.TENANT_NOT_GRANTED, client_id=client_id)
    return wanted


def bearer_token(authorization_header: str | None) -> str | None:
    """The credential of an ``Authorization: Bearer`` header, else ``None``."""

    if not authorization_header:
        return None
    scheme, _, credential = authorization_header.partition(" ")
    if scheme.lower() != "bearer" or not credential.strip():
        return None
    return credential.strip()


def looks_like_jwt(credential: str | None) -> bool:
    """True for a compact JWS shape. In ``dual`` mode such a credential is never retried as a
    static key: a refused token stays refused."""

    return credential is not None and credential.count(".") == 2


# --------------------------------------------------------------------------- token client


class WorkloadTokenUnavailable(RuntimeError):
    """No access token could be obtained. ``code`` is short and safe to log."""

    def __init__(self, code: str, *, retryable: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class TokenClientSettings:
    token_endpoint: str
    client_id: str
    auth_method: ClientAuthMethod = "client_secret_basic"
    # A token is refreshed this long before it expires, so an in-flight request never carries one
    # that expires on the wire.
    refresh_margin_seconds: int = 60
    max_attempts: int = 4
    backoff_base_seconds: float = 0.5
    backoff_cap_seconds: float = 8.0
    private_key_algorithm: str = "RS256"
    private_key_id: str | None = None

    def __post_init__(self) -> None:
        if not self.token_endpoint or not self.client_id:
            raise WorkloadIdentityConfigurationError(
                "the token client needs a token endpoint and a client id"
            )
        if self.auth_method == "private_key_jwt" and (
            self.private_key_algorithm not in ALLOWED_ALGORITHMS
        ):
            raise WorkloadIdentityConfigurationError(
                "private_key_jwt needs an RS256, PS256 or ES256 key"
            )


@dataclass(slots=True)
class _CachedToken:
    value: str = field(repr=False)
    expires_at: float


class WorkloadTokenClient:
    """Fetches client-credentials tokens per (audience, scopes) and caches them until shortly
    before expiry. ``credential`` returns the client secret, or the PEM private key for
    ``private_key_jwt``; it is called on every fetch so a rotated secret applies without restart."""

    def __init__(
        self,
        settings: TokenClientSettings,
        *,
        credential: Callable[[], Awaitable[str]],
        http: httpx.AsyncClient,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._settings = settings
        self._credential = credential
        self._http = http
        self._clock = clock
        self._sleep = sleep
        self._cache: dict[tuple[str, str], _CachedToken] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    def __repr__(self) -> str:
        return f"WorkloadTokenClient(client_id={self._settings.client_id!r})"

    @property
    def client_id(self) -> str:
        return self._settings.client_id

    async def token(self, audience: str, scopes: Iterable[str]) -> str:
        key = (audience, " ".join(sorted(set(scopes))))
        cached = self._usable(key)
        if cached is not None:
            return cached
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._usable(key)
            if cached is not None:
                return cached
            value, lifetime = await self._fetch_with_retry(key[1])
            self._cache[key] = _CachedToken(value, self._clock() + lifetime)
            return value

    def invalidate(self, audience: str, scopes: Iterable[str]) -> None:
        """Forget a cached token, e.g. after the receiver answered 401."""

        self._cache.pop((audience, " ".join(sorted(set(scopes)))), None)

    def _usable(self, key: tuple[str, str]) -> str | None:
        cached = self._cache.get(key)
        if cached is None:
            return None
        if cached.expires_at - self._settings.refresh_margin_seconds <= self._clock():
            return None
        return cached.value

    async def _fetch_with_retry(self, scope: str) -> tuple[str, float]:
        settings = self._settings
        last = WorkloadTokenUnavailable("token_endpoint_unavailable", retryable=True)
        for attempt in range(1, settings.max_attempts + 1):
            try:
                return await self._fetch(scope)
            except WorkloadTokenUnavailable as exc:
                last = exc
                if not exc.retryable or attempt == settings.max_attempts:
                    break
            delay = min(
                settings.backoff_cap_seconds, settings.backoff_base_seconds * 2 ** (attempt - 1)
            )
            await self._sleep(delay * random.uniform(0.75, 1.25))  # noqa: S311 - jitter only
        logger.warning(
            "workload_auth.token_fetch_failed",
            extra={"client_id": settings.client_id, "reason_code": last.code},
        )
        raise last

    async def _fetch(self, scope: str) -> tuple[str, float]:
        settings = self._settings
        form: dict[str, str] = {"grant_type": "client_credentials"}
        if scope:
            form["scope"] = scope
        auth: httpx.BasicAuth | None = None
        try:
            credential = await self._credential()
        except Exception:  # noqa: BLE001 - the secret store's message is not ours to repeat
            raise WorkloadTokenUnavailable("client_credential_unavailable", retryable=True) from None
        if settings.auth_method == "client_secret_basic":
            # RFC 6749 section 2.3.1: form-urlencode both parts before Basic encoding.
            auth = httpx.BasicAuth(quote(settings.client_id, safe=""), quote(credential, safe=""))
        elif settings.auth_method == "client_secret_post":
            form["client_id"] = settings.client_id
            form["client_secret"] = credential
        else:
            form["client_id"] = settings.client_id
            form["client_assertion_type"] = _CLIENT_ASSERTION_TYPE
            form["client_assertion"] = self._client_assertion(credential)
        try:
            response = await self._http.post(
                settings.token_endpoint,
                data=form,
                auth=auth,
                headers={"Accept": "application/json"},
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise WorkloadTokenUnavailable(
                f"token_transport_{type(exc).__name__}", retryable=True
            ) from None
        status = response.status_code
        if status == 429 or status >= 500:
            raise WorkloadTokenUnavailable(f"token_endpoint_{status}", retryable=True)
        if status != 200:
            # 400/401: invalid_client, unauthorized_client, invalid_scope. Repeating cannot help.
            raise WorkloadTokenUnavailable(_oauth_error(response, status), retryable=False)
        try:
            body = response.json()
        except ValueError:
            raise WorkloadTokenUnavailable("token_response_invalid", retryable=True) from None
        value = body.get("access_token") if isinstance(body, dict) else None
        token_type = body.get("token_type", "Bearer") if isinstance(body, dict) else None
        expires_in = body.get("expires_in") if isinstance(body, dict) else None
        if (
            not isinstance(value, str)
            or not value
            or not isinstance(token_type, str)
            or token_type.lower() != "bearer"
            or not isinstance(expires_in, int | float)
            or expires_in <= 0
        ):
            raise WorkloadTokenUnavailable("token_response_invalid", retryable=True)
        return value, float(expires_in)

    def _client_assertion(self, private_key_pem: str) -> str:
        settings = self._settings
        now = int(self._clock())
        headers = {"kid": settings.private_key_id} if settings.private_key_id else None
        try:
            return jwt.encode(
                {
                    "iss": settings.client_id,
                    "sub": settings.client_id,
                    "aud": settings.token_endpoint,
                    "jti": uuid.uuid4().hex,
                    "iat": now,
                    "exp": now + 60,
                },
                private_key_pem,
                algorithm=settings.private_key_algorithm,
                headers=headers,
            )
        except (jwt.PyJWTError, ValueError, TypeError):
            raise WorkloadTokenUnavailable("client_assertion_failed", retryable=False) from None


def _oauth_error(response: httpx.Response, status: int) -> str:
    try:
        body = response.json()
    except ValueError:
        return f"token_endpoint_{status}"
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, str) and error.replace("_", "").isalpha() and len(error) <= 64:
        return f"oauth_{error}"
    return f"token_endpoint_{status}"


def endpoint_origin(url: str) -> str:
    """``scheme://host[:port]`` of a URL, lower-cased, for audience lookup by destination."""

    parts = urlsplit(url)
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"
