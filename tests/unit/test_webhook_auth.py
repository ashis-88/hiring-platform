import pytest

from hiring_platform.security.webhook_auth import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    WebhookAuthenticationError,
    WebhookRejection,
    compute_signature,
    signed_headers,
    verify_webhook,
)

SECRET = "whsec-test"
NOW = 1_750_000_000
BODY = b'{"eventId":"e1","profiles":[]}'


def verify(headers: dict[str, str], body: bytes = BODY, now: int = NOW) -> None:
    verify_webhook(secret=SECRET, body=body, headers=headers, now=now, tolerance_seconds=300)


def test_accepts_valid_signature() -> None:
    verify(signed_headers(SECRET, NOW, BODY))


def test_signature_is_over_timestamp_and_raw_body() -> None:
    import hashlib
    import hmac

    expected = hmac.new(SECRET.encode(), f"{NOW}.".encode() + BODY, hashlib.sha256).hexdigest()
    assert compute_signature(SECRET, NOW, BODY) == expected


@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        ({TIMESTAMP_HEADER: str(NOW)}, WebhookRejection.SIGNATURE_MISSING),
        ({SIGNATURE_HEADER: "a" * 64}, WebhookRejection.TIMESTAMP_MISSING),
        (
            {SIGNATURE_HEADER: "XYZ", TIMESTAMP_HEADER: str(NOW)},
            WebhookRejection.SIGNATURE_MALFORMED,
        ),
        (
            {SIGNATURE_HEADER: "a" * 64, TIMESTAMP_HEADER: "soon"},
            WebhookRejection.TIMESTAMP_MALFORMED,
        ),
        (
            {SIGNATURE_HEADER: "a" * 64, TIMESTAMP_HEADER: str(NOW)},
            WebhookRejection.SIGNATURE_MISMATCH,
        ),
    ],
)
def test_rejections(headers: dict[str, str], reason: WebhookRejection) -> None:
    with pytest.raises(WebhookAuthenticationError) as info:
        verify(headers)
    assert info.value.reason is reason


@pytest.mark.parametrize("skew", [-301, 301, 10_000])
def test_rejects_stale_or_future_timestamps(skew: int) -> None:
    timestamp = NOW + skew
    with pytest.raises(WebhookAuthenticationError) as info:
        verify(signed_headers(SECRET, timestamp, BODY))
    assert info.value.reason is WebhookRejection.TIMESTAMP_OUTSIDE_WINDOW


def test_rejects_tampered_body() -> None:
    headers = signed_headers(SECRET, NOW, BODY)
    with pytest.raises(WebhookAuthenticationError) as info:
        verify(headers, body=BODY + b" ")
    assert info.value.reason is WebhookRejection.SIGNATURE_MISMATCH


def test_rejects_other_secret() -> None:
    headers = signed_headers("another-secret", NOW, BODY)
    with pytest.raises(WebhookAuthenticationError):
        verify(headers)
