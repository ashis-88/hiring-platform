"""Property 11: webhook authentication precedes parsing.

The verifier takes only bytes and headers, so it cannot parse. What must hold is that it accepts a
request exactly when the signature was made with the secret over that timestamp and those bytes,
within the freshness window. The webhook route (Wave 4) adds the "no stored row" half of the
property against the database.
"""

from hypothesis import given
from hypothesis import strategies as st

from hiring_platform.security.webhook_auth import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    WebhookAuthenticationError,
    compute_signature,
    verify_webhook,
)

TOLERANCE = 300
secrets_ = st.text(min_size=1, max_size=64)
bodies = st.binary(max_size=2048)
timestamps = st.integers(min_value=0, max_value=10**11)


def accepted(secret: str, body: bytes, headers: dict[str, str], now: int) -> bool:
    try:
        verify_webhook(
            secret=secret, body=body, headers=headers, now=now, tolerance_seconds=TOLERANCE
        )
    except WebhookAuthenticationError:
        return False
    return True


@given(secret=secrets_, body=bodies, timestamp=timestamps, skew=st.integers(-TOLERANCE, TOLERANCE))
def test_genuine_fresh_requests_are_accepted(
    secret: str, body: bytes, timestamp: int, skew: int
) -> None:
    headers = {
        SIGNATURE_HEADER: compute_signature(secret, timestamp, body),
        TIMESTAMP_HEADER: str(timestamp),
    }
    assert accepted(secret, body, headers, timestamp + skew)


@given(
    secret=secrets_,
    other_secret=secrets_,
    body=bodies,
    other_body=bodies,
    timestamp=timestamps,
)
def test_signature_from_another_secret_or_body_is_rejected(
    secret: str, other_secret: str, body: bytes, other_body: bytes, timestamp: int
) -> None:
    signature = compute_signature(other_secret, timestamp, other_body)
    headers = {SIGNATURE_HEADER: signature, TIMESTAMP_HEADER: str(timestamp)}
    genuine = signature == compute_signature(secret, timestamp, body)
    assert accepted(secret, body, headers, timestamp) is genuine


@given(secret=secrets_, body=bodies, timestamp=timestamps, skew=st.integers(TOLERANCE + 1, 10**6))
def test_stale_requests_are_rejected_even_when_signed(
    secret: str, body: bytes, timestamp: int, skew: int
) -> None:
    headers = {
        SIGNATURE_HEADER: compute_signature(secret, timestamp, body),
        TIMESTAMP_HEADER: str(timestamp),
    }
    assert not accepted(secret, body, headers, timestamp + skew)
    assert not accepted(secret, body, headers, timestamp - skew)


@given(
    secret=secrets_,
    body=bodies,
    signature=st.text(max_size=80),
    timestamp=st.text(max_size=20),
)
def test_arbitrary_headers_never_raise_anything_else(
    secret: str, body: bytes, signature: str, timestamp: str
) -> None:
    headers = {SIGNATURE_HEADER: signature, TIMESTAMP_HEADER: timestamp}
    # Only the documented exception type may escape; a crash here would be a 500 in the route.
    accepted(secret, body, headers, 1_750_000_000)
