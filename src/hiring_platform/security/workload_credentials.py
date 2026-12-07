"""Hiring Platform composition of workload identity (V2 task 4.1).

Outbound, each downstream call path has its own :class:`OutboundCredential`, so each requests only
the scopes it needs: the Outreach intake (``candidate-engagement:intake.write``), the Outreach
handoff read (``candidate-engagement:handoff.read``) and the Interview Agent
(``interview-execution:session.write`` and ``session.read``). The tenant the current unit of work
acts for (:func:`acting_for_tenant`) travels as the ``X-Workload-Tenant`` selector, which the
receiver accepts only when it is inside the token's signed tenant grant.

Inbound, the Outreach status-event receiver verifies tokens with audience ``hiring-platform`` and
scope ``hiring:status.write``; see ``api/routes/outreach_events.py``.

The legacy static credentials (``outreach-api-token``, ``outreach-downstream-token``,
``interview-agent-api-key``) are read only in ``static`` and ``dual`` mode. In ``oauth2`` mode no
code path fetches them.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from hiring_platform.config import Settings
from hiring_platform.observability.http import instrumented_client
from hiring_platform.security.secrets import SecretProviderPort
from hiring_platform.security.workload_identity import (
    TENANT_HEADER,
    JwksCache,
    LoggingWorkloadAuditSink,
    TokenClientSettings,
    VerifierSettings,
    WorkloadAuditSink,
    WorkloadAuthMode,
    WorkloadTokenClient,
    WorkloadTokenUnavailable,
    WorkloadTokenVerifier,
    acting_tenant,
    parse_allowed_clients,
)

logger = logging.getLogger("hiring_platform.workload")

STATUS_EVENT_SCOPE = "hiring:status.write"
OUTREACH_INTAKE_SCOPES: tuple[str, ...] = ("candidate-engagement:intake.write",)
OUTREACH_HANDOFF_SCOPES: tuple[str, ...] = ("candidate-engagement:handoff.read",)
INTERVIEW_AGENT_SCOPES: tuple[str, ...] = (
    "interview-execution:session.write",
    "interview-execution:session.read",
)

StaticHeaders = Callable[[], dict[str, str]]


class OutboundCredential:
    """Authentication headers for one downstream audience, according to the workload mode."""

    def __init__(
        self,
        *,
        mode: WorkloadAuthMode,
        audience: str,
        scopes: tuple[str, ...],
        tokens: WorkloadTokenClient | None,
        static_headers: StaticHeaders | None,
        audit: WorkloadAuditSink,
    ) -> None:
        if mode != "static" and tokens is None:
            raise ValueError("a token client is required outside static mode")
        if mode != "oauth2" and static_headers is None:
            raise ValueError("a static credential is required in static and dual mode")
        self._mode = mode
        self._audience = audience
        self._scopes = scopes
        self._tokens = tokens
        self._static_headers = static_headers
        self._audit = audit

    def __repr__(self) -> str:
        return f"OutboundCredential(mode={self._mode!r}, audience={self._audience!r})"

    async def headers(self) -> dict[str, str]:
        """Raise :class:`WorkloadTokenUnavailable` when no credential can be produced."""

        if self._mode == "static":
            assert self._static_headers is not None
            return self._static_headers()
        assert self._tokens is not None
        try:
            token = await self._tokens.token(self._audience, self._scopes)
        except WorkloadTokenUnavailable as exc:
            if self._mode == "dual" and self._static_headers is not None:
                self._audit.static_fallback_used(audience=self._audience, reason=exc.code)
                return self._static_headers()
            raise
        headers = {"Authorization": f"Bearer {token}"}
        tenant = acting_tenant()
        if tenant is not None:
            headers[TENANT_HEADER] = str(tenant)
        return headers

    def refused(self) -> None:
        """The receiver answered 401: drop the cached token so the next call fetches a fresh one
        (a rotated credential version is the usual cause)."""

        if self._tokens is not None:
            self._tokens.invalidate(self._audience, self._scopes)


@dataclass
class WorkloadComponents:
    mode: WorkloadAuthMode
    audit: WorkloadAuditSink
    tokens: WorkloadTokenClient | None
    verifier: WorkloadTokenVerifier | None
    outreach_intake: OutboundCredential
    outreach_handoff: OutboundCredential
    interview_agent: OutboundCredential
    http: httpx.AsyncClient | None

    async def close(self) -> None:
        if self.http is not None:
            await self.http.aclose()


def build_workload_components(
    settings: Settings, secrets: SecretProviderPort
) -> WorkloadComponents:
    mode: WorkloadAuthMode = settings.workload_auth_mode
    audit = LoggingWorkloadAuditSink("hiring-platform")
    tokens: WorkloadTokenClient | None = None
    verifier: WorkloadTokenVerifier | None = None
    http: httpx.AsyncClient | None = None

    if mode != "static":
        assert settings.workload_token_endpoint is not None  # enforced by Settings
        assert settings.workload_issuer is not None
        assert settings.workload_jwks_url is not None
        # The identity provider gets no internal trace context (V2 task 12.1).
        http = instrumented_client(
            timeout=httpx.Timeout(settings.workload_token_timeout_seconds), propagate=False
        )
        secret_name = (
            settings.workload_private_key_secret_name
            if settings.workload_client_auth_method == "private_key_jwt"
            else settings.workload_client_secret_name
        )

        async def credential() -> str:
            return secrets.get(secret_name).reveal()

        tokens = WorkloadTokenClient(
            TokenClientSettings(
                token_endpoint=settings.workload_token_endpoint,
                client_id=settings.workload_client_id,
                auth_method=settings.workload_client_auth_method,
                max_attempts=2,
                private_key_algorithm=settings.workload_private_key_algorithm,
                private_key_id=settings.workload_private_key_id,
            ),
            credential=credential,
            http=http,
        )
        verifier = WorkloadTokenVerifier(
            VerifierSettings(
                issuer=settings.workload_issuer,
                jwks_url=settings.workload_jwks_url,
                audience=settings.workload_audience,
                allowed_clients=parse_allowed_clients(
                    {
                        client_id: policy.model_dump()
                        for client_id, policy in settings.workload_allowed_clients.items()
                    }
                ),
                leeway_seconds=settings.workload_leeway_seconds,
                max_token_lifetime_seconds=settings.workload_max_token_lifetime_seconds,
            ),
            jwks=JwksCache(settings.workload_jwks_url, http=http),
            audit=audit,
        )

    def bearer(secret_name: str) -> StaticHeaders | None:
        if mode == "oauth2":
            return None
        return lambda: {"Authorization": f"Bearer {secrets.get(secret_name).reveal()}"}

    def api_key(secret_name: str) -> StaticHeaders | None:
        if mode == "oauth2":
            return None
        return lambda: {"X-API-Key": secrets.get(secret_name).reveal()}

    return WorkloadComponents(
        mode=mode,
        audit=audit,
        tokens=tokens,
        verifier=verifier,
        outreach_intake=OutboundCredential(
            mode=mode,
            audience=settings.outreach_workload_audience,
            scopes=OUTREACH_INTAKE_SCOPES,
            tokens=tokens,
            static_headers=bearer(settings.outreach_token_secret),
            audit=audit,
        ),
        outreach_handoff=OutboundCredential(
            mode=mode,
            audience=settings.outreach_workload_audience,
            scopes=OUTREACH_HANDOFF_SCOPES,
            tokens=tokens,
            static_headers=bearer(settings.outreach_downstream_token_secret),
            audit=audit,
        ),
        interview_agent=OutboundCredential(
            mode=mode,
            audience=settings.interview_agent_workload_audience,
            scopes=INTERVIEW_AGENT_SCOPES,
            tokens=tokens,
            static_headers=api_key(settings.interview_agent_api_key_secret),
            audit=audit,
        ),
        http=http,
    )
