"""HTTP transport for partner connectors: auth, quota, classification, retries and health.

One :meth:`PartnerTransport.call` is one connector operation:

1. take a token from the tenant's quota bucket (``ProviderQuotaError`` when empty or blocked);
2. send with the current credential version's auth headers;
3. classify the response: 2xx/3xx success; 401/403 ``auth``; 404 and other 4xx ``permanent``;
   429 ``quota`` (the bucket is blocked until ``Retry-After``); 5xx, timeouts and connection
   errors ``retryable``;
4. retry ``retryable`` failures with the shared backoff policy, and wait out a short
   ``Retry-After`` inline; a longer one raises ``ProviderQuotaError`` so the caller reschedules.
   A write (non-GET) that timed out is not repeated, because the partner may have applied it;
5. on an ``auth`` failure, refresh the OAuth2 token once, then fall over to the next credential
   version when one is configured (zero-downtime rotation);
6. record the outcome in connector health.

No URL, header value or body is logged. Path values are URL-encoded, so a partner identifier can
never change the path.
"""

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx

from hiring_platform.connectors.contract import EndpointSpec, PartnerContract
from hiring_platform.connectors.credentials import PartnerAuthenticator
from hiring_platform.connectors.scope import require_tenant
from hiring_platform.connectors.state import CallOutcome, ConnectorStatePort
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.sourcing.errors import (
    ProviderAuthError,
    ProviderError,
    ProviderNotFoundError,
    ProviderQuotaError,
    ProviderRequestError,
    ProviderUnavailableError,
)
from hiring_platform.sourcing.http import RetryPolicy, retry_after_seconds

logger = logging.getLogger("hiring_platform.connectors.transport")

_CLOCK_SLACK_SECONDS = 0.05


@dataclass
class PartnerTransport:
    provider: SourceProvider
    contract: PartnerContract
    base_url: str
    client: httpx.AsyncClient
    auth: PartnerAuthenticator
    state: ConnectorStatePort
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    #: Wait out a partner ``Retry-After`` inline only when it is this short.
    max_inline_retry_after_seconds: float = 10.0
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    rng: random.Random = field(default_factory=random.Random)

    def url(self, endpoint: EndpointSpec, values: Mapping[str, str] | None = None) -> str:
        path = endpoint.path
        for name, value in (values or {}).items():
            path = path.replace("{" + name + "}", quote(value, safe=""))
        if "{" in path:
            raise ProviderRequestError(
                f"{self.provider.value} endpoint path has unfilled placeholders",
                code="contract_path_unfilled",
            )
        return self.base_url.rstrip("/") + path

    async def call(
        self,
        operation: str,
        endpoint: EndpointSpec,
        *,
        path_values: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        accept: str = "application/json",
    ) -> httpx.Response:
        tenant_id = require_tenant()
        url = self.url(endpoint, path_values)
        headers = {**self.contract.default_headers, **endpoint.headers, "Accept": accept}
        version: int | None = None
        expiry: datetime | None = None
        try:
            response, version, expiry = await self._with_rotation(
                tenant_id, endpoint.method, url, headers, params, json_body
            )
        except ProviderError as exc:
            await self._record(
                tenant_id,
                CallOutcome(
                    operation=operation,
                    succeeded=False,
                    error_class=exc.error_class,
                    error_code=exc.code[:64],
                ),
            )
            raise
        await self._record(
            tenant_id,
            CallOutcome(
                operation=operation,
                succeeded=True,
                credential_version=version,
                credential_expires_at=expiry,
                token_expires_at=self.auth.token_expires_at(tenant_id, version),
                rotation_pending=self.auth.rotation_pending(tenant_id),
            ),
        )
        return response

    async def _record(self, tenant_id: UUID, outcome: CallOutcome) -> None:
        try:
            await self.state.record_outcome(tenant_id, self.provider.value, outcome)
        except Exception as exc:  # noqa: BLE001 - health must never fail the call it describes
            logger.warning(
                "connector_health_record_failed",
                extra={"provider": self.provider.value, "exception_type": type(exc).__name__},
            )

    async def _with_rotation(
        self,
        tenant_id: UUID,
        method: str,
        url: str,
        headers: dict[str, str],
        params: Mapping[str, Any] | None,
        json_body: Any,
    ) -> tuple[httpx.Response, int, datetime | None]:
        last_auth: ProviderAuthError | None = None
        oauth = self.contract.auth.kind == "oauth2_client_credentials"
        for version in self.auth.attempt_order(tenant_id):
            # OAuth2: one extra try with a fresh token before moving to the next version, because
            # a 401 usually means the cached token expired early.
            for _ in range(2 if oauth else 1):
                try:
                    auth_headers, expiry = await self.auth.headers(tenant_id, version)
                except ProviderAuthError as exc:
                    last_auth = exc
                    break  # this version is missing or invalid; try the next one
                try:
                    response = await self._send(
                        tenant_id, method, url, {**headers, **auth_headers}, params, json_body
                    )
                except ProviderAuthError as exc:
                    last_auth = exc
                    self.auth.invalidate(tenant_id, version)
                    continue
                if version != self.auth.versions.current:
                    logger.warning(
                        "connector_credential_fallback",
                        extra={"provider": self.provider.value, "credential_version": version},
                    )
                self.auth.mark_working(tenant_id, version)
                return response, version, expiry
        assert last_auth is not None  # attempt_order is never empty
        raise last_auth

    async def _send(
        self,
        tenant_id: UUID,
        method: str,
        url: str,
        headers: dict[str, str],
        params: Mapping[str, Any] | None,
        json_body: Any,
    ) -> httpx.Response:
        name = self.provider.value
        last_code = "no_attempt"
        throttled_for: float | None = None
        for attempt in range(1, self.policy.max_attempts + 1):
            await self.state.acquire(tenant_id, name, self.contract.quota)
            wait: float | None = None
            throttled_for = None
            try:
                response = await self.client.request(
                    method,
                    url,
                    params=dict(params) if params else None,
                    json=json_body,
                    headers=headers,
                )
            except httpx.TimeoutException:
                last_code = "timeout"
                if method != "GET":
                    # The partner may have acted on a write we never heard back about; repeating
                    # it could post a job twice. The caller decides (job posts key on external_id).
                    break
            except httpx.TransportError:
                last_code = "connection_error"
            else:
                status = response.status_code
                if status < 400:
                    return response
                last_code = f"http_{status}"
                if status in (401, 403):
                    raise ProviderAuthError(
                        f"{name} rejected credentials ({status})", code=last_code
                    )
                if status == 404:
                    raise ProviderNotFoundError(f"{name} returned 404", code=last_code)
                if status == 429:
                    throttled_for = retry_after_seconds(response.headers.get("retry-after"))
                    if throttled_for is None:
                        throttled_for = float(self.contract.quota.default_retry_after_seconds)
                    await self.state.throttled(tenant_id, name, throttled_for, self.contract.quota)
                    if throttled_for > self.max_inline_retry_after_seconds:
                        raise ProviderQuotaError(
                            f"{name} throttled the tenant",
                            retry_after_seconds=throttled_for,
                            code=last_code,
                        )
                    wait = throttled_for + _CLOCK_SLACK_SECONDS
                elif status >= 500:
                    hinted = retry_after_seconds(response.headers.get("retry-after"))
                    wait = (
                        None
                        if hinted is None
                        else min(hinted, self.max_inline_retry_after_seconds)
                    )
                else:
                    raise ProviderRequestError(f"{name} returned {status}", code=last_code)
            if attempt == self.policy.max_attempts:
                break
            delay = wait if wait is not None else self.policy.delay(attempt, self.rng)
            logger.info(
                "connector_retry",
                extra={
                    "provider": name,
                    "attempt": attempt,
                    "problem": last_code,
                    "delay_seconds": round(delay, 2),
                },
            )
            await self.sleep(delay)
        if throttled_for is not None:
            raise ProviderQuotaError(
                f"{name} kept throttling after {self.policy.max_attempts} attempts",
                retry_after_seconds=throttled_for,
                code=last_code,
            )
        raise ProviderUnavailableError(
            f"{name} unavailable after {self.policy.max_attempts} attempts: {last_code}",
            code=last_code,
        )
