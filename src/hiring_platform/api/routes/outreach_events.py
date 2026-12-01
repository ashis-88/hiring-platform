"""Outreach_Service downstream status-event receiver.

Same order as the partner webhook receiver: read the raw bytes, authenticate them with the
tenant's signing secret, and only then parse. Every authentication failure, including an unknown
tenant or a missing secret, returns the same 401. A 202 is sent only after the event and its
processing command have committed; a repeated ``event_id`` gets 200 and changes nothing.
"""

import logging
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from hiring_platform.api.dependencies import ContainerDep, CorrelationId
from hiring_platform.errors import DomainError
from hiring_platform.interviews.contracts import StatusEventV1
from hiring_platform.interviews.events import status_event_secret_name, store_status_event
from hiring_platform.security.secrets import SecretNotFoundError
from hiring_platform.security.webhook_auth import (
    WebhookAuthenticationError,
    verify_iso_timestamp_webhook,
)

router = APIRouter(tags=["outreach-events"])
logger = logging.getLogger("hiring_platform.outreach_events")


def _rejected() -> DomainError:
    return DomainError(
        code="webhook_authentication_failed",
        message="The webhook could not be authenticated.",
        status_code=401,
    )


@router.post("/tenants/{tenant_id}/outreach/status-events", status_code=202)
async def receive_status_event(
    tenant_id: UUID,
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
        secret = container.secrets.get(status_event_secret_name(tenant_id)).reveal()
        verify_iso_timestamp_webhook(
            secret=secret,
            body=body,
            headers=request.headers,
            now=datetime.now(UTC),
            tolerance_seconds=container.settings.webhook_timestamp_tolerance_seconds,
        )
    except SecretNotFoundError:
        logger.warning("status_event_secret_missing")
        raise _rejected() from None
    except WebhookAuthenticationError as exc:
        logger.warning("status_event_rejected", extra={"reason_code": exc.reason.value})
        raise _rejected() from None

    try:
        event = StatusEventV1.model_validate_json(body)
    except ValidationError:
        raise DomainError(
            code="status_event_invalid",
            message="The body is not a valid downstream-status-v1 event.",
            status_code=400,
        ) from None

    async with container.db.tenant_transaction(tenant_id) as session:
        stored = await store_status_event(
            session,
            tenant_id=tenant_id,
            event=event,
            body=body,
            correlation_id=correlation_id,
        )
    logger.info(
        "status_event_received",
        extra={
            "event_id": str(event.event_id),
            "event_type": event.event_type,
            "duplicate": not stored,
            "correlation_id": str(correlation_id),
        },
    )
    if not stored:
        return JSONResponse(
            status_code=200, content={"event_id": str(event.event_id), "duplicate": True}
        )
    return JSONResponse(
        status_code=202, content={"event_id": str(event.event_id), "accepted": True}
    )
