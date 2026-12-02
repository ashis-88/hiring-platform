"""Outreach_Service client port.

The port returns the HTTP status and body for every response it receives and raises only when no
response arrived (timeout, connection failure). Classifying the response is the forwarder's job.
The HTTP adapter authenticates as the ``upstream_system`` principal with a bearer token fetched by
name from the secret provider on every call, so a rotated token takes effect without a restart. With
workload identity (V2 task 4.1) it sends a client-credentials access token with scope
``candidate-engagement:intake.write`` instead; see ``security/workload_credentials.py``.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable
from uuid import UUID, uuid4

import httpx

from hiring_platform.security.secrets import SecretProviderPort
from hiring_platform.security.workload_credentials import OutboundCredential
from hiring_platform.security.workload_identity import WorkloadTokenUnavailable


class OutreachTransportError(Exception):
    """No HTTP response was received."""


@dataclass(frozen=True, slots=True)
class OutreachResponse:
    status_code: int
    body: dict[str, Any] | None
    retry_after: str | None = None


@runtime_checkable
class OutreachClientPort(Protocol):
    async def submit(
        self, body: bytes, *, idempotency_key: str, correlation_id: UUID
    ) -> OutreachResponse: ...


class HttpOutreachClient:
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
        self._url = base_url.rstrip("/") + "/outreach-records"
        self._token: Callable[[], str] = lambda: secrets.get(token_secret).reveal()
        # Workload identity (V2 task 4.1). Without one, the legacy static bearer token is sent.
        self._credential = credential

    async def _auth_headers(self) -> dict[str, str]:
        if self._credential is None:
            return {"Authorization": f"Bearer {self._token()}"}
        try:
            return await self._credential.headers()
        except WorkloadTokenUnavailable as exc:
            raise OutreachTransportError(f"workload_{exc.code}") from None

    async def submit(
        self, body: bytes, *, idempotency_key: str, correlation_id: UUID
    ) -> OutreachResponse:
        headers = {
            **(await self._auth_headers()),
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
            "X-Correlation-ID": str(correlation_id),
        }
        try:
            response = await self._client.post(self._url, content=body, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise OutreachTransportError(type(exc).__name__) from exc
        if response.status_code == 401 and self._credential is not None:
            self._credential.refused()
        try:
            parsed = response.json()
        except (ValueError, json.JSONDecodeError):
            parsed = None
        return OutreachResponse(
            status_code=response.status_code,
            body=parsed if isinstance(parsed, dict) else None,
            retry_after=response.headers.get("retry-after"),
        )


@dataclass
class InMemoryOutreachClient:
    """Test double that behaves like the Outreach_Service intake idempotency: the same key with
    the same body replays the first response; the same key with a different body is a 409."""

    scripted: list[OutreachResponse | Exception] = field(default_factory=list)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    _accepted: dict[str, tuple[bytes, OutreachResponse]] = field(default_factory=dict)

    async def submit(
        self, body: bytes, *, idempotency_key: str, correlation_id: UUID
    ) -> OutreachResponse:
        self.calls.append((idempotency_key, json.loads(body)))
        if self.scripted:
            outcome = self.scripted.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            if outcome.status_code != 201:
                return outcome
        if idempotency_key in self._accepted:
            first_body, first = self._accepted[idempotency_key]
            if first_body != body:
                return OutreachResponse(409, {"code": "idempotency_conflict"})
            return first
        response = OutreachResponse(
            201,
            {
                "intake_id": str(uuid4()),
                "intake_status": "accepted",
                "outreach_record_id": str(uuid4()),
                "submitted_at": json.loads(body)["submitted_at"],
            },
        )
        self._accepted[idempotency_key] = (body, response)
        return response

    @property
    def records_created(self) -> int:
        return len(self._accepted)
