"""Partner webhook receiver.

Order matters: read raw bytes, authenticate them with the tenant's secret for this provider
(the provider's verifier: the partner contract's scheme, or the Fake_Sources scheme locally), check
the signed timestamp is inside the window, and only then parse. Every authentication failure,
including an unknown tenant, a missing secret or a provider with no webhook in its contract,
returns the same 401 so the endpoint reveals nothing about which tenants or providers exist.

Replay protection and idempotency (V2 task 13): the delivery id (or, without one, the signature)
is recorded in ``connector_webhook_deliveries`` in the same transaction as the raw records, so a
replayed delivery is acknowledged as a duplicate and stored once; ``webhook_events`` still
de-duplicates redeliveries of the same event. Nothing is acknowledged before it is stored.
"""

import logging
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from hiring_platform.api.dependencies import ContainerDep, CorrelationId
from hiring_platform.connectors.webhooks import (
    PartnerWebhookVerifier,
    legacy_webhook_secret_name,
    record_delivery,
)
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.errors import DomainError
from hiring_platform.ingestion.raw_store import PushStoreResult, store_push_batch
from hiring_platform.security.secrets import SecretNotFoundError
from hiring_platform.security.webhook_auth import WebhookAuthenticationError
from hiring_platform.sourcing.errors import WebhookPayloadError

router = APIRouter(tags=["webhooks"])
logger = logging.getLogger("hiring_platform.webhooks")


def webhook_secret_name(provider: SourceProvider, tenant_id: UUID) -> str:
    """The Fake_Sources (interim) webhook secret name. Partner secrets are versioned."""

    return legacy_webhook_secret_name(provider, tenant_id)


def _rejected() -> DomainError:
    return DomainError(
        code="webhook_authentication_failed",
        message="The webhook could not be authenticated.",
        status_code=401,
    )


@router.get("/tenants/{tenant_id}/sources/{provider}/webhooks")
async def webhook_challenge(
    tenant_id: UUID, provider: SourceProvider, request: Request, container: ContainerDep
) -> JSONResponse:
    """Endpoint-ownership challenge, for partners whose contract defines one (LinkedIn)."""

    verifier = container.webhook_verifiers.get(provider)
    param = verifier.challenge_param if isinstance(verifier, PartnerWebhookVerifier) else None
    if not isinstance(verifier, PartnerWebhookVerifier) or param is None:
        raise DomainError(code="not_found", message="Not found.", status_code=404)
    try:
        answer = verifier.challenge_response(
            tenant_id=tenant_id, code=request.query_params.get(param, "")
        )
    except (SecretNotFoundError, WebhookAuthenticationError):
        logger.warning("webhook_challenge_rejected", extra={"provider": provider.value})
        raise _rejected() from None
    return JSONResponse(status_code=200, content=answer)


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

    verifier = container.webhook_verifiers.get(provider)
    if verifier is None:
        logger.warning("webhook_not_configured", extra={"provider": provider.value})
        raise _rejected()
    received_at = datetime.now(UTC)
    try:
        delivery = verifier.verify(
            tenant_id=tenant_id, body=body, headers=request.headers, now=received_at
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

    result: PushStoreResult | None = None
    async with container.db.tenant_transaction(tenant_id) as session:
        fresh = await record_delivery(
            session,
            tenant_id=tenant_id,
            provider=provider,
            delivery=delivery,
            body=body,
            provider_event_id=batch.event_id,
        )
        if fresh:
            result = await store_push_batch(
                session,
                tenant_id=tenant_id,
                provider=provider,
                batch=batch,
                correlation_id=correlation_id,
            )
    try:
        await container.connector_state.record_webhook(
            tenant_id, provider.value, received_at, delivery.signed_at
        )
    except Exception as exc:  # noqa: BLE001 - health must not fail an accepted delivery
        logger.warning(
            "webhook_health_record_failed",
            extra={"provider": provider.value, "exception_type": type(exc).__name__},
        )
    if result is None or result.duplicate:
        return JSONResponse(
            status_code=200, content={"event_id": batch.event_id, "duplicate": True}
        )
    return JSONResponse(
        status_code=202,
        content={"event_id": batch.event_id, "accepted": len(result.record_ids)},
    )
