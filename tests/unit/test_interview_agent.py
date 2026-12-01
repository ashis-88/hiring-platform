"""Interview Agent port: the HTTP adapter over a mock transport, the local fake and the selector."""

import base64
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from hiring_platform.config import Settings
from hiring_platform.interviews.agent import (
    API_KEY_HEADER,
    AgentAuthError,
    AgentNotFoundError,
    AgentRejectedError,
    AgentUnavailableError,
    HttpInterviewAgent,
    InterviewAgentConfigurationError,
    LocalInterviewAgent,
    PrepareRequest,
    ResumeFile,
    evaluation_dimensions,
    interview_time_limit,
    require_interview_agent,
    validate_interview_agent,
)
from hiring_platform.security.secrets import SecretNotFoundError, SecretValue

API_KEY = "agent-key-1"
BASE = "http://agent.test"


class DictSecrets:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def get(self, name: str) -> SecretValue:
        if name not in self.values:
            raise SecretNotFoundError(name)
        return SecretValue(self.values[name])


Handler = Callable[[httpx.Request], httpx.Response]


def agent_over(handler: Handler, *, secrets: DictSecrets | None = None) -> HttpInterviewAgent:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return HttpInterviewAgent(
        client,
        base_url=BASE + "/",
        secrets=secrets or DictSecrets({"agent-key": API_KEY}),
        api_key_secret="agent-key",
    )


def prepare_request(resume: ResumeFile | None = None) -> PrepareRequest:
    return PrepareRequest(
        candidate_id="c-1",
        job_description="Build services.",
        candidate_profile_text="Name: A\nSkills\nSkill: Java\n",
        resume_file=resume,
        meeting_link="https://meet.example/abc",
    )


async def test_prepare_sends_key_json_and_base64_resume() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"session_id": "s-1", "questions": ["q1", "q2"]})

    resume = ResumeFile("cv.pdf", "application/pdf", b"%PDF-1.4 \x00\xff bytes")
    prepared = await agent_over(handler).prepare(prepare_request(resume))

    assert prepared.session_id == "s-1" and prepared.questions == ["q1", "q2"]
    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == f"{BASE}/api/interviews/prepare"
    assert request.headers[API_KEY_HEADER] == API_KEY
    assert request.headers["content-type"] == "application/json"
    body = json.loads(request.content)
    assert body["candidate_id"] == "c-1"
    assert body["meeting_link"] == "https://meet.example/abc"
    assert body["languages"] == ["en"]
    assert body["resume_file"]["filename"] == "cv.pdf"
    assert body["resume_file"]["content_type"] == "application/pdf"
    assert base64.b64decode(body["resume_file"]["data"]) == resume.data
    # The agent requires both; the defaults are a 30-minute session scored on one dimension.
    assert body["behavior"] == {
        "question_kinds": ["technical", "behavioral"],
        "time_limit_minutes": 30,
    }
    assert body["evaluation_criteria"] == {
        "dimensions": [{"name": "Overall", "scale_lower": 1, "scale_upper": 5}]
    }


def test_prepare_body_carries_slot_length_and_skill_dimensions() -> None:
    request = PrepareRequest(
        candidate_id="c-1",
        job_description="Build services.",
        candidate_profile_text="profile",
        resume_file=None,
        meeting_link="https://meet.google.com/abc-defg-hij",
        time_limit_minutes=interview_time_limit(45),
        dimensions=evaluation_dimensions(["Java", " java ", "", "Spring Boot"]),
    )
    body = request.to_json()
    assert body["behavior"]["time_limit_minutes"] == 45
    assert [d["name"] for d in body["evaluation_criteria"]["dimensions"]] == [
        "Java",
        "Spring Boot",
    ]


@pytest.mark.parametrize(("duration", "limit"), [(0, 1), (1, 1), (45, 45), (240, 240), (600, 240)])
def test_time_limit_is_clamped_to_the_agent_range(duration: int, limit: int) -> None:
    assert interview_time_limit(duration) == limit


def test_dimensions_default_and_cap() -> None:
    assert evaluation_dimensions([]) == ("Overall",)
    assert evaluation_dimensions(["  "]) == ("Overall",)
    assert len(evaluation_dimensions([f"S{i}" for i in range(30)])) == 20


async def test_prepare_without_resume_sends_null() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"session_id": "s-1"})

    await agent_over(handler).prepare(prepare_request())
    assert bodies[0]["resume_file"] is None


async def test_start_status_and_report_paths() -> None:
    calls: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.raw_path.decode(), request.content))
        assert request.headers[API_KEY_HEADER] == API_KEY
        if request.url.path.endswith("/start"):
            return httpx.Response(200, json={"bot_id": "b-1"})
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"session_id": "s/1", "state": "in_progress"})
        return httpx.Response(200, json={"score": 7, "extra": True})

    agent = agent_over(handler)
    assert (await agent.start("s/1")).bot_id == "b-1"
    assert (await agent.status("s/1")).state == "in_progress"
    assert await agent.report("s/1") == {"score": 7, "extra": True}
    # The session id is percent-encoded into one path segment.
    assert [c[:2] for c in calls] == [
        ("POST", "/api/interviews/s%2F1/start"),
        ("GET", "/api/interviews/s%2F1/status"),
        ("GET", "/api/interviews/s%2F1/report"),
    ]
    assert json.loads(calls[0][2]) == {"questions": None}


async def test_report_404_means_not_ready() -> None:
    agent = agent_over(lambda _: httpx.Response(404, json={"detail": "not ready"}))
    assert await agent.report("s-1") is None


def _raise_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


def _raise_connect(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    ("handler", "expected", "code"),
    [
        (lambda _: httpx.Response(401), AgentAuthError, "agent_auth_401"),
        (lambda _: httpx.Response(403), AgentAuthError, "agent_auth_403"),
        (lambda _: httpx.Response(429), AgentUnavailableError, "http_429"),
        (lambda _: httpx.Response(503), AgentUnavailableError, "http_503"),
        (lambda _: httpx.Response(200, text="not json"), AgentUnavailableError, "invalid_response"),
        (
            lambda _: httpx.Response(200, json={"nope": 1}),
            AgentUnavailableError,
            "invalid_response",
        ),
        (_raise_timeout, AgentUnavailableError, "transport_ReadTimeout"),
        (_raise_connect, AgentUnavailableError, "transport_ConnectError"),
        (lambda _: httpx.Response(409, json={}), AgentRejectedError, "agent_rejected_409"),
    ],
)
async def test_prepare_error_classification(
    handler: Handler, expected: type[Exception], code: str
) -> None:
    with pytest.raises(expected) as caught:
        await agent_over(handler).prepare(prepare_request())
    assert getattr(caught.value, "code", None) == code


async def test_prepare_400_carries_field_and_message() -> None:
    agent = agent_over(
        lambda _: httpx.Response(
            400, json={"detail": {"field": "meeting_link", "message": "bad link"}}
        )
    )
    with pytest.raises(AgentRejectedError) as caught:
        await agent.prepare(prepare_request())
    assert (caught.value.status_code, caught.value.field, caught.value.message) == (
        400,
        "meeting_link",
        "bad link",
    )


async def test_prepare_422_list_detail_is_rejected_with_location() -> None:
    agent = agent_over(
        lambda _: httpx.Response(
            422, json={"detail": [{"loc": ["body", "languages"], "msg": "required"}]}
        )
    )
    with pytest.raises(AgentRejectedError) as caught:
        await agent.prepare(prepare_request())
    assert caught.value.field == "body.languages" and caught.value.message == "required"


@pytest.mark.parametrize("method", ["start", "status"])
async def test_start_and_status_404_is_not_found(method: str) -> None:
    agent = agent_over(lambda _: httpx.Response(404))
    with pytest.raises(AgentNotFoundError):
        await getattr(agent, method)("s-1")


async def test_api_key_is_read_on_every_call() -> None:
    secrets = DictSecrets({"agent-key": "first"})
    keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers[API_KEY_HEADER])
        return httpx.Response(404)

    agent = agent_over(handler, secrets=secrets)
    await agent.report("s")
    secrets.values["agent-key"] = "rotated"
    await agent.report("s")
    assert keys == ["first", "rotated"]


def test_request_repr_hides_content() -> None:
    request = prepare_request(ResumeFile("secret-name.pdf", "application/pdf", b"cv"))
    text = repr(request) + repr(request.resume_file)
    assert "meet.example" not in text and "Build services" not in text
    assert "secret-name" not in text


# ----- local fake -----


async def test_local_agent_lifecycle_with_controlled_clock() -> None:
    now = [datetime(2030, 1, 1, tzinfo=UTC)]
    agent = LocalInterviewAgent(environment="test", complete_after_seconds=60, clock=lambda: now[0])
    prepared = await agent.prepare(prepare_request())
    assert (await agent.status(prepared.session_id)).state == "prepared"
    assert await agent.report(prepared.session_id) is None
    first = await agent.start(prepared.session_id)
    again = await agent.start(prepared.session_id)  # idempotent once started
    assert first.bot_id == again.bot_id
    assert (await agent.status(prepared.session_id)).state == "in_progress"
    now[0] += timedelta(seconds=61)
    assert (await agent.status(prepared.session_id)).state == "completed"
    report = await agent.report(prepared.session_id)
    assert report is not None and report["generated_by"] == "local-interview-agent"


async def test_local_agent_rejects_empty_fields_and_unknown_sessions() -> None:
    agent = LocalInterviewAgent(environment="test")
    blank = PrepareRequest("c", " ", "profile", None, "https://m")
    with pytest.raises(AgentRejectedError) as caught:
        await agent.prepare(blank)
    assert caught.value.field == "job_description"
    with pytest.raises(AgentNotFoundError):
        await agent.start("missing")
    with pytest.raises(AgentNotFoundError):
        await agent.status("missing")


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_local_agent_is_forbidden_in_production_like(environment: str) -> None:
    with pytest.raises(InterviewAgentConfigurationError):
        LocalInterviewAgent(environment=environment)  # type: ignore[arg-type]


# ----- selector -----


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def test_selector_uses_local_in_test() -> None:
    selected = require_interview_agent(
        None, settings=_settings(environment="test"), secrets=DictSecrets({})
    )
    assert isinstance(selected.agent, LocalInterviewAgent) and selected.owned_client is None


async def test_selector_builds_http_adapter_when_injected_without_instance() -> None:
    selected = require_interview_agent(
        None,
        settings=_settings(environment="test", interview_agent_backend="injected"),
        secrets=DictSecrets({}),
    )
    assert isinstance(selected.agent, HttpInterviewAgent)
    assert selected.owned_client is not None
    await selected.owned_client.aclose()


def test_selector_requires_https_in_production_like() -> None:
    settings = _settings(
        environment="test",
        interview_agent_backend="injected",
        interview_agent_base_url="http://agent.internal",
    ).model_copy(update={"environment": "production"})
    with pytest.raises(InterviewAgentConfigurationError, match="https"):
        require_interview_agent(None, settings=settings, secrets=DictSecrets({}))


def test_shape_check_refuses_non_adapters() -> None:
    with pytest.raises(InterviewAgentConfigurationError):
        validate_interview_agent(object())
    agent = LocalInterviewAgent(environment="test")
    assert validate_interview_agent(agent) is agent
