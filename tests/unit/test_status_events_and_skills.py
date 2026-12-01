"""ISO-timestamp status-event verification (Property 2), handoff client and classification, and
``Skill:`` lines in generated CV text (Property 8)."""

import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from fake_sources import resumes
from fake_sources.generator import generate_people
from hiring_platform.cv.profile_snapshot import SnapshotFacts, render_snapshot
from hiring_platform.forwarding.client import OutreachTransportError
from hiring_platform.interviews.handoff_client import (
    HandoffResponse,
    HttpOutreachHandoffClient,
    InMemoryOutreachHandoffClient,
)
from hiring_platform.interviews.handoffs import (
    HandoffInvalidError,
    HandoffUnavailableError,
    fetch_handoff,
)
from hiring_platform.security.secrets import SecretNotFoundError, SecretValue
from hiring_platform.security.webhook_auth import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    WebhookAuthenticationError,
    WebhookRejection,
    compute_iso_signature,
    verify_iso_timestamp_webhook,
)
from tests.outreach_contract import CHECKOUT

SECRET = "status-secret"
NOW = datetime(2030, 5, 1, 12, 0, tzinfo=UTC)
BODY = b'{"schema_version":"downstream-status-v1"}'


def signed(timestamp: str, body: bytes = BODY, secret: str = SECRET) -> dict[str, str]:
    return {
        SIGNATURE_HEADER: compute_iso_signature(secret, timestamp, body),
        TIMESTAMP_HEADER: timestamp,
    }


def verify(headers: dict[str, str], body: bytes = BODY) -> None:
    verify_iso_timestamp_webhook(
        secret=SECRET, body=body, headers=headers, now=NOW, tolerance_seconds=300
    )


@pytest.mark.parametrize(
    "timestamp",
    [
        NOW.isoformat(),
        (NOW - timedelta(seconds=299)).isoformat(),
        (NOW + timedelta(seconds=60)).isoformat(),
        NOW.replace(microsecond=123456).isoformat(),
        "2030-05-01T17:30:00+05:30",
        "2030-05-01T12:00:00Z",
    ],
)
def test_iso_timestamp_accepted(timestamp: str) -> None:
    verify(signed(timestamp))


@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        ({}, WebhookRejection.SIGNATURE_MISSING),
        ({SIGNATURE_HEADER: "a" * 64}, WebhookRejection.TIMESTAMP_MISSING),
        ({SIGNATURE_HEADER: "xyz", TIMESTAMP_HEADER: NOW.isoformat()},
         WebhookRejection.SIGNATURE_MALFORMED),
        (signed("1777777777"), WebhookRejection.TIMESTAMP_MALFORMED),
        (signed("2030-05-01T12:00:00"), WebhookRejection.TIMESTAMP_MALFORMED),
        (signed("2030-13-45T99:00:00+00:00"), WebhookRejection.TIMESTAMP_MALFORMED),
        (signed((NOW - timedelta(seconds=301)).isoformat()),
         WebhookRejection.TIMESTAMP_OUTSIDE_WINDOW),
        (signed((NOW + timedelta(hours=1)).isoformat()),
         WebhookRejection.TIMESTAMP_OUTSIDE_WINDOW),
        (signed(NOW.isoformat(), secret="other"), WebhookRejection.SIGNATURE_MISMATCH),
    ],
)  # fmt: skip
def test_iso_timestamp_rejections(headers: dict[str, str], reason: WebhookRejection) -> None:
    with pytest.raises(WebhookAuthenticationError) as caught:
        verify(headers)
    assert caught.value.reason is reason


def test_signature_covers_body_and_timestamp_text_verbatim() -> None:
    headers = signed(NOW.isoformat())
    with pytest.raises(WebhookAuthenticationError):
        verify(headers, body=BODY + b" ")
    # The same instant written differently is a different signed message.
    respelled = {**headers, TIMESTAMP_HEADER: "2030-05-01T12:00:00Z"}
    with pytest.raises(WebhookAuthenticationError) as caught:
        verify(respelled)
    assert caught.value.reason is WebhookRejection.SIGNATURE_MISMATCH


@given(body=st.binary(max_size=512), skew=st.integers(-300, 300))
def test_property_2_any_body_signed_in_window_verifies(body: bytes, skew: int) -> None:
    timestamp = (NOW + timedelta(seconds=skew)).isoformat()
    verify(signed(timestamp, body), body)


@given(body=st.binary(min_size=1, max_size=256), flip=st.integers(0, 255))
def test_property_2_any_tampered_body_is_refused(body: bytes, flip: int) -> None:
    headers = signed(NOW.isoformat(), body)
    index = flip % len(body)
    tampered = body[:index] + bytes([body[index] ^ 0x01]) + body[index + 1 :]
    with pytest.raises(WebhookAuthenticationError):
        verify(headers, tampered)


def test_outreach_sign_status_event_verifies_here() -> None:
    """Contract: the Outreach_Service's own signer produces requests this receiver accepts."""

    source = CHECKOUT / "src"
    if not (source / "candidate_outreach").exists():
        pytest.skip("Outreach_Service checkout not found next to this repository")
    if str(source) not in sys.path:
        sys.path.append(str(source))
    try:
        from candidate_outreach.handoff.status_events import StatusEvent, sign_status_event
    except ImportError as exc:  # pragma: no cover - depends on the sibling checkout
        pytest.skip(f"Outreach_Service status_events not importable: {exc}")

    from hiring_platform.interviews.contracts import StatusEventV1

    event = StatusEvent(
        event_id=uuid4(),
        event_type="interview.scheduled",
        outreach_record_id=uuid4(),
        interview_status="scheduled",
        occurred_at=NOW,
        correlation_id=uuid4(),
    )
    body, headers = sign_status_event(event, secret=SECRET.encode(), timestamp=NOW.isoformat())
    lowered = {k.lower(): v for k, v in headers.items()}
    verify(lowered, body)
    parsed = StatusEventV1.model_validate_json(body)
    assert parsed.event_id == event.event_id and parsed.event_type == "interview.scheduled"


# ----- handoff client and classification -----


class DictSecrets:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def get(self, name: str) -> SecretValue:
        if name not in self.values:
            raise SecretNotFoundError(name)
        return SecretValue(self.values[name])


def handoff_document(record: UUID, **overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "outreach_record_id": str(record),
        "interview_status": "scheduled",
        "candidate": {"candidate_id": str(uuid4()), "full_name": "A B", "email": "a@example.in"},
        "role_title": "Engineer",
        "role_summary": "Builds things",
        "job_description_reference": "job:1",
        "slot": {
            "confirmed_slot_id": str(uuid4()),
            "starts_at": "2030-05-02T04:30:00+00:00",
            "local_datetime": "2030-05-02T10:00",
            "timezone_name": "Asia/Kolkata",
            "duration_minutes": 45,
        },
        "skill_match": {"java": "met"},
        "calendar_event_id": "cal-1",
        "meet_url": "https://meet.example/abc",
        "downstream_owns_execution": True,
        "downstream_owns_results": True,
        "added_later": "ignored",
    }
    document.update(overrides)
    return document


async def test_http_handoff_client_sends_bearer_and_correlation() -> None:
    record, correlation = uuid4(), uuid4()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=handoff_document(record))

    client = HttpOutreachHandoffClient(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        base_url="http://outreach.test/v1/",
        secrets=DictSecrets({"downstream": "tok-1"}),
        token_secret="downstream",
    )
    response = await client.fetch(record, correlation_id=correlation)
    assert response.status_code == 200 and response.body is not None
    [request] = seen
    assert str(request.url) == f"http://outreach.test/v1/outreach-records/{record}/handoff"
    assert request.headers["authorization"] == "Bearer tok-1"
    assert request.headers["x-correlation-id"] == str(correlation)


async def test_http_handoff_client_non_json_and_transport_errors() -> None:
    def text(_: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    def build(handler: Any) -> HttpOutreachHandoffClient:
        return HttpOutreachHandoffClient(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            base_url="http://o/v1",
            secrets=DictSecrets({"t": "x"}),
            token_secret="t",
        )

    assert await build(text).fetch(uuid4(), correlation_id=uuid4()) == HandoffResponse(502, None)
    with pytest.raises(OutreachTransportError):
        await build(boom).fetch(uuid4(), correlation_id=uuid4())


@pytest.mark.parametrize(
    ("response", "error", "code"),
    [
        (HandoffResponse(403, {"code": "access_denied"}), HandoffUnavailableError,
         "handoff_refused_403"),
        (HandoffResponse(401, None), HandoffUnavailableError, "handoff_http_401"),
        (HandoffResponse(429, None), HandoffUnavailableError, "handoff_http_429"),
        (HandoffResponse(503, None), HandoffUnavailableError, "handoff_http_503"),
        (HandoffResponse(404, None), HandoffInvalidError, "handoff_http_404"),
        (HandoffResponse(200, None), HandoffInvalidError, "handoff_not_json"),
        (HandoffResponse(200, {"x": 1}), HandoffInvalidError, "handoff_schema_invalid"),
        (OutreachTransportError("ConnectError"), HandoffUnavailableError,
         "handoff_transport_ConnectError"),
    ],
)  # fmt: skip
async def test_fetch_handoff_classification(
    response: HandoffResponse | Exception, error: type[Exception], code: str
) -> None:
    client = InMemoryOutreachHandoffClient(scripted=[response])
    with pytest.raises(error) as caught:
        await fetch_handoff(client, uuid4(), correlation_id=uuid4())
    assert getattr(caught.value, "code", None) == code


async def test_fetch_handoff_checks_record_and_ownership() -> None:
    record = uuid4()
    client = InMemoryOutreachHandoffClient(handoffs={record: handoff_document(uuid4())})
    with pytest.raises(HandoffInvalidError, match="handoff_record_mismatch"):
        await fetch_handoff(client, record, correlation_id=uuid4())
    client.handoffs[record] = handoff_document(record, downstream_owns_execution=False)
    with pytest.raises(HandoffInvalidError, match="handoff_execution_not_downstream"):
        await fetch_handoff(client, record, correlation_id=uuid4())
    client.handoffs[record] = handoff_document(record)
    handoff = await fetch_handoff(client, record, correlation_id=uuid4())
    assert handoff.slot.duration_minutes == 45 and handoff.meet_url == "https://meet.example/abc"


# ----- Skill lines (Property 8) -----

skill_names = st.text(
    alphabet=st.characters(blacklist_categories=("Cc", "Cs", "Zl", "Zp")), min_size=1, max_size=40
).filter(lambda s: s.strip() == s and s != "")


def _facts(skills: tuple[str, ...]) -> SnapshotFacts:
    return SnapshotFacts(
        full_name="Test Person",
        providers=("naukri",),
        location="Pune",
        preferred_locations=(),
        total_experience_years=Decimal("4"),
        current_title="Engineer",
        current_employer=None,
        notice_period_days=None,
        skills=skills,
        education=(),
    )


def _skill_values(text: str) -> list[str]:
    return [line.removeprefix("Skill: ") for line in text.splitlines() if line.startswith("Skill:")]


@given(skills=st.lists(skill_names, max_size=12).map(tuple))
def test_property_8_snapshot_lists_each_skill_on_its_own_line(skills: tuple[str, ...]) -> None:
    text = render_snapshot(_facts(skills)).decode("utf-8")
    assert _skill_values(text) == list(skills)
    assert ("Skills" in text.splitlines()) == bool(skills)
    assert not any(line.startswith("Skills:") for line in text.splitlines())


@given(seed=st.integers(0, 2**31))
def test_property_8_fake_resume_lists_each_skill(seed: int) -> None:
    person = generate_people(seed, 1)[0]
    text = resumes.render(person, "txt").decode("utf-8")
    assert _skill_values(text) == list(person.skills)
    assert resumes.render(person, "txt") == resumes.render(person, "txt")


def test_fake_docx_resume_lists_skill_lines() -> None:
    import io

    from docx import Document

    person = generate_people(3, 1)[0]
    document = Document(io.BytesIO(resumes.render(person, "docx")))
    text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert _skill_values(text) == list(person.skills)
