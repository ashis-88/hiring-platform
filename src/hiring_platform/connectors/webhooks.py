"""Applicant webhook verification and replay protection, per provider.

Order in the receiver: read raw bytes, verify the signature over those bytes, check the signed
timestamp is inside the window, record the delivery id (a repeat is a duplicate), and only then
parse. Every rejection is the same 401 to the caller (see ``api/routes/webhooks.py``).

- :class:`InterimWebhookVerifier` is the Fake_Sources scheme (HMAC-SHA256 hex over
  ``{unix timestamp}.{body}``), kept for local and test.
- :class:`PartnerWebhookVerifier` follows the partner contract's ``webhook`` section (headers,
  encoding, prefix, string-to-sign, optional timestamp) and accepts the current and the next
  webhook secret version, so a secret can be rotated without rejecting deliveries. LinkedIn's
  published scheme (``X-LI-Signature`` = hex HMAC-SHA256 of ``"hmacsha256=" + raw body`` under the
  app's client secret, no timestamp, de-duplicate by notification id) fits this model:
  https://learn.microsoft.com/en-us/linkedin/shared/api-guide/webhook-validation

When a partner signs no timestamp, the delivery-id ledger is the only replay protection; its rows
are never pruned. When a partner sends no delivery id (header or body), the signature is the
delivery identity: an exact replay has the same signature, and a genuine redelivery signed at a
new timestamp is caught by the event-level de-duplication in ``webhook_events``.
"""

import base64
import binascii
import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol, runtime_checkable
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.connectors.contract import WebhookSpec
from hiring_platform.connectors.credentials import CredentialVersions, secret_name_for
from hiring_platform.connectors.paths import get_path
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.persistence.models import ConnectorWebhookDelivery
from hiring_platform.security.secrets import SecretNotFoundError, SecretProviderPort
from hiring_platform.security.webhook_auth import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    WebhookAuthenticationError,
    WebhookRejection,
    verify_webhook,
)

DELIVERY_ID_HEADER = "x-webhook-delivery-id"
_DELIVERY_ID = re.compile(r"^[A-Za-z0-9._:\-]{1,200}$")
_HEX = re.compile(r"^[a-f0-9]{64}$")
_BASE64 = re.compile(r"^[A-Za-z0-9+/]{43}=$")
_DIGITS = re.compile(r"^[0-9]{1,15}$")
_CHALLENGE_CODE = re.compile(r"^[A-Za-z0-9\-]{8,128}$")


@dataclass(frozen=True, slots=True)
class VerifiedDelivery:
    delivery_id: str
    signed_at: datetime | None
    credential_version: int | None


@runtime_checkable
class WebhookVerifierPort(Protocol):
    def verify(
        self, *, tenant_id: UUID, body: bytes, headers: Mapping[str, str], now: datetime
    ) -> VerifiedDelivery:
        """Raise ``WebhookAuthenticationError`` or ``SecretNotFoundError`` unless authentic."""
        ...


def legacy_webhook_secret_name(provider: SourceProvider, tenant_id: UUID) -> str:
    return f"webhook-{provider.value}-{tenant_id}"


def _delivery_id(headers: Mapping[str, str], header: str | None, signature: str) -> str:
    if header is not None:
        value = headers.get(header)
        if value is not None and _DELIVERY_ID.fullmatch(value):
            return value
    return "sig:" + hashlib.sha256(signature.encode("ascii", "replace")).hexdigest()


class InterimWebhookVerifier:
    """The Fake_Sources (interim contract) scheme. Local and test only."""

    def __init__(
        self, *, provider: SourceProvider, secrets: SecretProviderPort, tolerance_seconds: int
    ) -> None:
        self._provider = provider
        self._secrets = secrets
        self._tolerance = tolerance_seconds

    def verify(
        self, *, tenant_id: UUID, body: bytes, headers: Mapping[str, str], now: datetime
    ) -> VerifiedDelivery:
        secret = self._secrets.get(legacy_webhook_secret_name(self._provider, tenant_id)).reveal()
        verify_webhook(
            secret=secret,
            body=body,
            headers=headers,
            now=int(now.timestamp()),
            tolerance_seconds=self._tolerance,
        )
        signed_at = datetime.fromtimestamp(int(headers[TIMESTAMP_HEADER]), UTC)
        return VerifiedDelivery(
            delivery_id=_delivery_id(headers, DELIVERY_ID_HEADER, headers[SIGNATURE_HEADER]),
            signed_at=signed_at,
            credential_version=None,
        )


class PartnerWebhookVerifier:
    def __init__(
        self,
        *,
        provider: SourceProvider,
        spec: WebhookSpec,
        secrets: SecretProviderPort,
        secret_template: str,
        versions: CredentialVersions,
        tolerance_seconds: int,
    ) -> None:
        self._provider = provider
        self._spec = spec
        self._secrets = secrets
        self._template = secret_template
        self._versions = versions
        self._tolerance = tolerance_seconds

    def _signed_at(self, text: str) -> datetime:
        fmt = self._spec.timestamp_format
        if fmt in ("unix_seconds", "unix_millis"):
            if not _DIGITS.fullmatch(text):
                raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_MALFORMED)
            value = int(text)
            seconds = value / 1000 if fmt == "unix_millis" else value
            try:
                return datetime.fromtimestamp(seconds, UTC)
            except (OverflowError, OSError, ValueError):
                raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_MALFORMED) from None
        if len(text) > 64:
            raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_MALFORMED)
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_MALFORMED) from None
        if parsed.tzinfo is None:
            raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_MALFORMED)
        return parsed

    def _decode(self, signature: str) -> bytes:
        if self._spec.signature_prefix:
            if not signature.startswith(self._spec.signature_prefix):
                raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MALFORMED)
            signature = signature[len(self._spec.signature_prefix) :]
        try:
            if self._spec.encoding == "hex":
                if not _HEX.fullmatch(signature.lower()):
                    raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MALFORMED)
                return bytes.fromhex(signature)
            if not _BASE64.fullmatch(signature):
                raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MALFORMED)
            return base64.b64decode(signature, validate=True)
        except (ValueError, binascii.Error):
            raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MALFORMED) from None

    def signed_message(self, timestamp_text: str | None, body: bytes) -> bytes:
        prefix = self._spec.signed_payload[: -len("{body}")]
        prefix = prefix.replace("{timestamp}", timestamp_text or "")
        return prefix.encode("utf-8") + body

    def sign(self, secret: str, timestamp_text: str | None, body: bytes) -> str:
        """The header value a partner would send. Used by the certification harness."""

        digest = hmac.new(
            secret.encode("utf-8"), self.signed_message(timestamp_text, body), hashlib.sha256
        ).digest()
        if self._spec.encoding == "hex":
            encoded = digest.hex()
        else:
            encoded = base64.b64encode(digest).decode("ascii")
        return self._spec.signature_prefix + encoded

    def _secrets_in_order(self, tenant_id: UUID) -> list[tuple[int, str]]:
        found: list[tuple[int, str]] = []
        for version in self._versions.ordered():
            name = secret_name_for(self._template, tenant_id, version)
            try:
                found.append((version, self._secrets.get(name).reveal()))
            except SecretNotFoundError:
                continue
        if not found:
            raise SecretNotFoundError(f"no {self._provider.value} webhook secret is configured")
        return found

    def challenge_response(self, *, tenant_id: UUID, code: str) -> dict[str, str]:
        """Answer an endpoint-ownership challenge with the current secret version.

        The same secret signs deliveries, so an unauthenticated challenge endpoint is an HMAC
        oracle. Only codes shaped like the partner's (UUID-like: letters, digits, hyphens) are
        answered; such a code can never be a string-to-sign (``hmacsha256={...}``) for a body.
        """

        spec = self._spec.challenge
        if spec is None:
            raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MISSING)
        if not _CHALLENGE_CODE.fullmatch(code):
            raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MALFORMED)
        _, secret = self._secrets_in_order(tenant_id)[0]
        answer = hmac.new(secret.encode("utf-8"), code.encode("utf-8"), hashlib.sha256).hexdigest()
        return {spec.echo_field: code, spec.response_field: answer}

    @property
    def challenge_param(self) -> str | None:
        return self._spec.challenge.query_param if self._spec.challenge else None

    def _body_delivery_id(self, body: bytes) -> str | None:
        if self._spec.delivery_id_path is None:
            return None
        try:
            document = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        value = get_path(document, self._spec.delivery_id_path)
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        return value if isinstance(value, str) and _DELIVERY_ID.fullmatch(value) else None

    def verify(
        self, *, tenant_id: UUID, body: bytes, headers: Mapping[str, str], now: datetime
    ) -> VerifiedDelivery:
        signature = headers.get(self._spec.signature_header)
        if signature is None:
            raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MISSING)
        timestamp_text: str | None = None
        signed_at: datetime | None = None
        if self._spec.timestamp_header is not None:
            raw_timestamp = headers.get(self._spec.timestamp_header)
            if raw_timestamp is None:
                raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_MISSING)
            timestamp_text = raw_timestamp.strip()
        provided = self._decode(signature.strip())
        if timestamp_text is not None:
            signed_at = self._signed_at(timestamp_text)
            if abs((now - signed_at).total_seconds()) > self._tolerance:
                raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_OUTSIDE_WINDOW)
        message = self.signed_message(timestamp_text, body)
        for version, secret in self._secrets_in_order(tenant_id):
            expected = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).digest()
            if hmac.compare_digest(expected, provided):
                header_id = (
                    headers.get(self._spec.delivery_id_header)
                    if self._spec.delivery_id_header
                    else None
                )
                if header_id is not None and not _DELIVERY_ID.fullmatch(header_id):
                    header_id = None
                delivery_id = header_id or self._body_delivery_id(body)
                return VerifiedDelivery(
                    delivery_id=delivery_id or _delivery_id(headers, None, signature),
                    signed_at=signed_at,
                    credential_version=version,
                )
        raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MISMATCH)


async def record_delivery(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    provider: SourceProvider,
    delivery: VerifiedDelivery,
    body: bytes,
    provider_event_id: str | None,
) -> bool:
    """Record a verified delivery. ``False`` when this delivery id was already recorded."""

    inserted = await session.execute(
        pg_insert(ConnectorWebhookDelivery)
        .values(
            tenant_id=tenant_id,
            provider=provider.value,
            delivery_id=delivery.delivery_id,
            provider_event_id=provider_event_id[:255] if provider_event_id else None,
            signed_at=delivery.signed_at,
            body_sha256=hashlib.sha256(body).hexdigest(),
            credential_version=delivery.credential_version,
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "provider", "delivery_id"])
        .returning(ConnectorWebhookDelivery.delivery_id)
    )
    return inserted.scalar_one_or_none() is not None
