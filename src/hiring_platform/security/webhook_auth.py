"""HMAC verification for inbound partner webhooks.

The verifier sees only raw bytes and headers. It must run before anything parses the body: a
signature computed over a re-serialized model is not a signature over what was sent, and parsing
unauthenticated input is attack surface. The scheme matches the Outreach_Service's webhooks:
HMAC-SHA256 over ``{timestamp}.{raw body}``, hex-encoded, with the Unix timestamp in its own header.
"""

import hashlib
import hmac
import re
from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum

SIGNATURE_HEADER = "x-webhook-signature"
TIMESTAMP_HEADER = "x-webhook-timestamp"

_SIGNATURE = re.compile(r"^[a-f0-9]{64}$")
_TIMESTAMP = re.compile(r"^[0-9]{1,12}$")


class WebhookRejection(StrEnum):
    SIGNATURE_MISSING = "signature_missing"
    SIGNATURE_MALFORMED = "signature_malformed"
    SIGNATURE_MISMATCH = "signature_mismatch"
    TIMESTAMP_MISSING = "timestamp_missing"
    TIMESTAMP_MALFORMED = "timestamp_malformed"
    TIMESTAMP_OUTSIDE_WINDOW = "timestamp_outside_window"


class WebhookAuthenticationError(Exception):
    """Carries the internal reason. The API returns one generic response for every reason, because
    telling a caller why its signature was refused is an oracle."""

    def __init__(self, reason: WebhookRejection) -> None:
        super().__init__(reason.value)
        self.reason = reason


def compute_signature(secret: str, timestamp: int, body: bytes) -> str:
    message = str(timestamp).encode("ascii") + b"." + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def signed_headers(secret: str, timestamp: int, body: bytes) -> dict[str, str]:
    """Headers a sender attaches. Used by Fake_Sources and tests."""

    return {
        SIGNATURE_HEADER: compute_signature(secret, timestamp, body),
        TIMESTAMP_HEADER: str(timestamp),
    }


def verify_webhook(
    *,
    secret: str,
    body: bytes,
    headers: Mapping[str, str],
    now: int,
    tolerance_seconds: int,
) -> None:
    """Raise :class:`WebhookAuthenticationError` unless the request is authentic and fresh.

    ``headers`` must have lower-case keys (Starlette's ``Headers`` satisfies this).
    """

    signature = headers.get(SIGNATURE_HEADER)
    timestamp_text = headers.get(TIMESTAMP_HEADER)
    if signature is None:
        raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MISSING)
    if timestamp_text is None:
        raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_MISSING)
    if not _SIGNATURE.fullmatch(signature):
        raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MALFORMED)
    if not _TIMESTAMP.fullmatch(timestamp_text):
        raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_MALFORMED)
    timestamp = int(timestamp_text)
    if abs(now - timestamp) > tolerance_seconds:
        raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_OUTSIDE_WINDOW)
    expected = compute_signature(secret, timestamp, body)
    if not hmac.compare_digest(expected, signature):
        raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MISMATCH)


_ISO_TIMESTAMP = re.compile(r"^[0-9][0-9T:.+\-Z ]{9,63}$")


def compute_iso_signature(secret: str, timestamp: str, body: bytes) -> str:
    """HMAC-SHA256 over ``{timestamp}.{body}`` where ``timestamp`` is the header text verbatim."""

    message = timestamp.encode("utf-8") + b"." + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_iso_timestamp_webhook(
    *,
    secret: str,
    body: bytes,
    headers: Mapping[str, str],
    now: datetime,
    tolerance_seconds: int,
) -> None:
    """Verify an Outreach_Service downstream status event.

    Same construction as :func:`verify_webhook`, but the Outreach_Service puts an ISO-8601
    date-time in ``x-webhook-timestamp`` (``datetime.now(UTC).isoformat()``) and signs over that
    string exactly as sent. The header text is therefore signed verbatim and parsed only for the
    freshness check; a value without a UTC offset is malformed.
    """

    signature = headers.get(SIGNATURE_HEADER)
    timestamp_text = headers.get(TIMESTAMP_HEADER)
    if signature is None:
        raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MISSING)
    if timestamp_text is None:
        raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_MISSING)
    if not _SIGNATURE.fullmatch(signature):
        raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MALFORMED)
    if not _ISO_TIMESTAMP.fullmatch(timestamp_text):
        raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_MALFORMED)
    try:
        sent_at = datetime.fromisoformat(timestamp_text)
    except ValueError:
        raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_MALFORMED) from None
    if sent_at.tzinfo is None or sent_at.utcoffset() is None:
        raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_MALFORMED)
    if abs((now - sent_at).total_seconds()) > tolerance_seconds:
        raise WebhookAuthenticationError(WebhookRejection.TIMESTAMP_OUTSIDE_WINDOW)
    expected = compute_iso_signature(secret, timestamp_text, body)
    if not hmac.compare_digest(expected, signature):
        raise WebhookAuthenticationError(WebhookRejection.SIGNATURE_MISMATCH)
