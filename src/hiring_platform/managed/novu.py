"""Operator notifications through the Novu REST API (V2 task 12.1; design.md notifier = Novu).

Novu only delivers. What to notify, and at most once per category and subject, is decided here:
notifications are ``notify_operator`` outbox commands keyed ``notify_operator:{category}:{subject}``
(``workers/notifier.py``). The Novu workflow must therefore be a plain delivery step with no
Novu-side digest, delay or preference gate that could merge or drop an alert.

* ``POST /v1/events/trigger`` to the operator topic. ``transactionId`` and the ``Idempotency-Key``
  header are both the SHA-256 of ``{tenant_id}:{category}:{subject}``, so an outbox retry is the
  same trigger rather than a second alert.
* The payload is the tenant id, the category and the notification details passed through
  ``security.redaction.redact``. Callers already pass identifiers and closed codes only; the
  redaction is a second line of defence for free-text reasons.
* 401 or 403 invalidates the cached API key (the usual cause is a rotated key) and is retryable,
  as are 409 (the same idempotency key is still being processed), 429, 5xx and transport errors.
  Any other 4xx is permanent and dead-letters the command.
* No ``traceparent`` is sent: Novu is a third party.

Readiness is ``GET /v1/integrations``. It resolves the API key through the secret provider (cached)
and never returns or logs it.
"""

from __future__ import annotations

import hashlib
from typing import Any
from uuid import UUID

import httpx

from hiring_platform.readiness import ReadinessFailure, ReadinessFailureCode
from hiring_platform.security.redaction import redact
from hiring_platform.security.secrets import SecretNotFoundError, SecretProviderPort
from hiring_platform.workers.errors import PermanentCommandError, RetryableCommandError

DEFAULT_NOVU_API_URL = "https://api.novu.co"
TRIGGER_PATH = "/v1/events/trigger"
PROBE_PATH = "/v1/integrations"


def novu_transaction_id(tenant_id: UUID, category: str, subject: str) -> str:
    digest = hashlib.sha256(f"{tenant_id}:{category}:{subject}".encode()).hexdigest()
    return f"hp-operator-{digest}"


class NovuOperatorNotifier:
    """``OperatorNotifierPort`` delivering to a Novu topic."""

    adapter_name = "novu-operator-alerts"
    readiness_capability = "operator_notifier.novu_integrations"

    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        secrets: SecretProviderPort,
        api_key_secret: str,
        workflow_id: str,
        topic_key: str,
        base_url: str = DEFAULT_NOVU_API_URL,
    ) -> None:
        if not workflow_id.strip() or not topic_key.strip():
            raise ValueError("a Novu operator workflow id and topic key are required")
        if not base_url.startswith(("https://", "http://")):
            raise ValueError("the Novu api url must be an http(s) url")
        root = base_url.rstrip("/")
        self._trigger_url = f"{root}{TRIGGER_PATH}"
        self._probe_url = f"{root}{PROBE_PATH}"
        self._client = client
        self._secrets = secrets
        self._api_key_secret = api_key_secret
        self._workflow_id = workflow_id
        self._topic_key = topic_key

    async def notify(self, tenant_id: UUID, category: str, details: dict[str, Any]) -> None:
        subject = str(details.get("subject", ""))
        transaction_id = novu_transaction_id(tenant_id, category, subject)
        token = self._api_key()
        try:
            response = await self._client.post(
                self._trigger_url,
                json={
                    "name": self._workflow_id,
                    "to": [{"type": "Topic", "topicKey": self._topic_key}],
                    "payload": {
                        "tenant_id": str(tenant_id),
                        "category": category,
                        "details": redact(details),
                    },
                    "transactionId": transaction_id,
                },
                headers={"Authorization": f"ApiKey {token}", "Idempotency-Key": transaction_id},
            )
        except httpx.TransportError as exc:
            raise RetryableCommandError(f"novu_unreachable:{type(exc).__name__}") from None
        status = response.status_code
        if status in {401, 403}:
            self._invalidate()
            raise RetryableCommandError(f"novu_unauthorized:{status}")
        if status in {409, 429} or status >= 500:
            raise RetryableCommandError(f"novu_unavailable:{status}")
        if not 200 <= status < 300:
            raise PermanentCommandError(f"novu_rejected:{status}")
        data = _json_data(response)
        if data.get("acknowledged") is not True or data.get("status") not in {
            None,
            "processed",
        }:
            # Novu accepted the request but will not run it (inactive workflow, no steps, empty
            # topic). Reporting that as delivered would record an alert nobody received.
            raise PermanentCommandError("novu_not_processed")

    async def readiness_check(self) -> None:
        try:
            token = self._api_key()
        except RetryableCommandError as exc:
            raise ReadinessFailure(
                ReadinessFailureCode.MISCONFIGURED, "novu api key is unavailable"
            ) from exc
        try:
            response = await self._client.get(
                self._probe_url, headers={"Authorization": f"ApiKey {token}"}
            )
        except httpx.TimeoutException as exc:
            raise ReadinessFailure(ReadinessFailureCode.TIMEOUT, "novu did not answer") from exc
        except httpx.TransportError as exc:
            raise ReadinessFailure(ReadinessFailureCode.UNREACHABLE, "novu unreachable") from exc
        if response.status_code in {401, 403}:
            self._invalidate()
            raise ReadinessFailure(ReadinessFailureCode.ACCESS_DENIED, "novu refused the api key")
        if not 200 <= response.status_code < 300:
            raise ReadinessFailure(ReadinessFailureCode.ERROR, "novu is not ready")

    async def aclose(self) -> None:
        await self._client.aclose()

    def _api_key(self) -> str:
        try:
            return self._secrets.get(self._api_key_secret).reveal()
        except SecretNotFoundError:
            raise RetryableCommandError("novu_api_key_missing") from None

    def _invalidate(self) -> None:
        invalidate = getattr(self._secrets, "invalidate", None)
        if callable(invalidate):
            invalidate(self._api_key_secret)

    def __repr__(self) -> str:
        return "NovuOperatorNotifier(workflow=[CONFIGURED])"


def _json_data(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    data = body.get("data") if isinstance(body, dict) else None
    return data if isinstance(data, dict) else {}
