"""Outreach_Service handoff client port.

``GET {outreach_base_url}/outreach-records/{outreach_record_id}/handoff`` returns the scheduled
interview package to a principal with the ``downstream_service`` role. Every refusal (not
scheduled yet, not allowed, other tenant) is the same generic 403.

Like the Phase A intake client, the port returns the status code and parsed body for every
response and raises :class:`OutreachTransportError` only when no response arrived; classifying the
response is the caller's job. The bearer credential is fetched by name on every call.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

import httpx

from hiring_platform.forwarding.client import OutreachTransportError
from hiring_platform.security.secrets import SecretProviderPort
from hiring_platform.security.workload_credentials import OutboundCredential
from hiring_platform.security.workload_identity import WorkloadTokenUnavailable

__all__ = [
    "HandoffResponse",
    "HttpOutreachHandoffClient",
    "InMemoryOutreachHandoffClient",
    "OutreachHandoffPort",
    "OutreachTransportError",
]


@dataclass(frozen=True, slots=True)
class HandoffResponse:
    status_code: int
    body: dict[str, Any] | None


@runtime_checkable
class OutreachHandoffPort(Protocol):
    async def fetch(self, outreach_record_id: UUID, *, correlation_id: UUID) -> HandoffResponse: ...


class HttpOutreachHandoffClient:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str,
        secrets: SecretProviderPort,
        token_secret: str,
        credential: OutboundCredential | None = None,
    ) -> None:
        self._client = client
        self._base = base_url.rstrip("/") + "/outreach-records"
        self._token: Callable[[], str] = lambda: secrets.get(token_secret).reveal()
        # Workload identity (V2 task 4.1): scope ``candidate-engagement:handoff.read``.
        self._credential = credential

    async def _auth_headers(self) -> dict[str, str]:
        if self._credential is None:
            return {"Authorization": f"Bearer {self._token()}"}
        try:
            return await self._credential.headers()
        except WorkloadTokenUnavailable as exc:
            raise OutreachTransportError(f"workload_{exc.code}") from None

    async def fetch(self, outreach_record_id: UUID, *, correlation_id: UUID) -> HandoffResponse:
        headers = {
            **(await self._auth_headers()),
            "Accept": "application/json",
            "X-Correlation-ID": str(correlation_id),
        }
        url = f"{self._base}/{UUID(str(outreach_record_id))}/handoff"
        try:
            response = await self._client.get(url, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise OutreachTransportError(type(exc).__name__) from exc
        if response.status_code == 401 and self._credential is not None:
            self._credential.refused()
        try:
            parsed = response.json()
        except (ValueError, json.JSONDecodeError):
            parsed = None
        return HandoffResponse(
            status_code=response.status_code,
            body=parsed if isinstance(parsed, dict) else None,
        )


@dataclass
class InMemoryOutreachHandoffClient:
    """Test adapter: serves stored handoff documents, or scripted responses first."""

    handoffs: dict[UUID, dict[str, Any]] = field(default_factory=dict)
    scripted: list[HandoffResponse | Exception] = field(default_factory=list)
    calls: list[UUID] = field(default_factory=list)

    async def fetch(self, outreach_record_id: UUID, *, correlation_id: UUID) -> HandoffResponse:
        self.calls.append(outreach_record_id)
        if self.scripted:
            outcome = self.scripted.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        document = self.handoffs.get(outreach_record_id)
        if document is None:
            return HandoffResponse(403, {"code": "access_denied"})
        return HandoffResponse(200, document)
