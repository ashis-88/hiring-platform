"""Partner webhook receiver.

Order matters: read raw bytes, authenticate them with the tenant's secret for this provider, and
only then parse. Every authentication failure, including an unknown tenant or a missing secret,
returns the same 401 so the endpoint reveals nothing about which tenants or providers exist.
"""

import logging
import time
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from hiring_platform.api.dependencies import ContainerDep, CorrelationId
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.errors import DomainError
from hiring_platform.ingestion.raw_store import store_push_batch
from hiring_platform.security.secrets import SecretNotFoundError
from hiring_platform.security.webhook_auth import WebhookAuthenticationError, verify_webhook
from hiring_platform.sourcing.errors import WebhookPayloadError

router = APIRouter(tags=["webhooks"])
logger = logging.getLogger("hiring_platform.webhooks")


def webhook_secret_name(provider: SourceProvider, tenant_id: UUID) -> str:
    return f"webhook-{provider.value}-{tenant_id}"


def _rejected() -> DomainError:
    return DomainError(
        code="webhook_authentication_failed",
        message="The webhook could not be authenticated.",
        status_code=401,
    )


@router.post("/tenants/{tenant_id}/sources/{provider}/webhooks", status_code=202)
async def receive_webhook(
    tenant_id: UUID,
    provider: SourceProvider,
    request: Request,
    container: ContainerDep,
    correlation_id: CorrelationId,
) -> JSONResponse:
    limit = container.settings.webhook_max_body_bytes
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise DomainError(
            code="payload_too_large", message="The body is too large.", status_code=413
        )
    body = await request.body()
    if len(body) > limit:
        raise DomainError(
            code="payload_too_large", message="The body is too large.", status_code=413
        )

    try:
        secret = container.secrets.get(webhook_secret_name(provider, tenant_id)).reveal()
        verify_webhook(
            secret=secret,
            body=body,
            headers=request.headers,
            now=int(time.time()),
            tolerance_seconds=container.settings.webhook_timestamp_tolerance_seconds,
        )
    except SecretNotFoundError:
        logger.warning("webhook_secret_missing", extra={"provider": provider.value})
        raise _rejected() from None
    except WebhookAuthenticationError as exc:
        logger.warning(
            "webhook_rejected", extra={"provider": provider.value, "reason_code": exc.reason.value}
        )
        raise _rejected() from None

    adapter = container.sources[provider]
    try:
        batch = adapter.parse_webhook(body)
    except WebhookPayloadError as exc:
        raise DomainError(
            code="webhook_payload_invalid",
            message=f"The webhook body is not a valid {provider.value} event: {exc}.",
            status_code=400,
        ) from None

    async with container.db.tenant_transaction(tenant_id) as session:
        result = await store_push_batch(
            session,
            tenant_id=tenant_id,
            provider=provider,
            batch=batch,
            correlation_id=correlation_id,
        )
    if result.duplicate:
        return JSONResponse(
            status_code=200, content={"event_id": batch.event_id, "duplicate": True}
        )
    return JSONResponse(
        status_code=202,
        content={"event_id": batch.event_id, "accepted": len(result.record_ids)},
    )
