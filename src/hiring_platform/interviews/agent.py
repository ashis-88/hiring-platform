"""Interview Agent port: prepare, start, status and report for one interview session.

The Interview Agent is a separate service. This module codes against its agreed HTTP contract
(every route takes ``X-API-Key`` in workload ``static`` mode, or a client-credentials bearer token
with ``interview-execution:session.*`` scopes in ``dual``/``oauth2`` mode, V2 task 4.1):

==========================================  ===============================================
``POST /api/interviews/prepare``            body includes ``behavior`` and
                                            ``evaluation_criteria`` (both required);
                                            ``{session_id, system_instruction, questions}``;
                                            400 ``{"detail": {"field", "message"}}``
``POST /api/interviews/{id}/start``         ``{"questions": null}`` -> ``{bot_id}``; 404 when
                                            the session is not prepared
``GET  /api/interviews/{id}/status``        ``{session_id, state, bot_id, failure_reason}``;
                                            404 when unknown
``GET  /api/interviews/{id}/report``        404 until ready, then a JSON object
==========================================  ===============================================

It follows the port triad: :class:`InterviewAgentPort`, :func:`validate_interview_agent`,
:class:`LocalInterviewAgent` (refused in staging and production) and
:func:`require_interview_agent`, which fails closed.

Adapters raise exactly four error types, and the scheduler decides what each means for the
interview: :class:`AgentRejectedError` (the request will never succeed), :class:`AgentNotFoundError`
(the session does not exist or is not in the expected state), :class:`AgentAuthError` (the API key
was refused) and :class:`AgentUnavailableError` (no usable response; try again later).
"""

import base64
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import quote
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hiring_platform.config import Settings
from hiring_platform.domain.enums import PRODUCTION_LIKE_ENVIRONMENTS, Environment
from hiring_platform.observability.http import instrumented_client
from hiring_platform.security.secrets import SecretProviderPort
from hiring_platform.security.workload_credentials import OutboundCredential
from hiring_platform.security.workload_identity import WorkloadTokenUnavailable

API_KEY_HEADER = "X-API-Key"
INTERVIEW_LANGUAGES: tuple[str, ...] = ("en",)
QUESTION_KINDS: tuple[str, ...] = ("technical", "behavioral")
DEFAULT_TIME_LIMIT_MINUTES = 30
MIN_TIME_LIMIT_MINUTES, MAX_TIME_LIMIT_MINUTES = 1, 240
DEFAULT_DIMENSIONS: tuple[str, ...] = ("Overall",)
MAX_DIMENSIONS = 20
SCORE_LOWER, SCORE_UPPER = 1, 5


def interview_time_limit(duration_minutes: int) -> int:
    """The slot length, clamped to what the agent accepts."""

    return max(MIN_TIME_LIMIT_MINUTES, min(MAX_TIME_LIMIT_MINUTES, duration_minutes))


def evaluation_dimensions(skill_names: Iterable[str]) -> tuple[str, ...]:
    """One dimension per required skill (case-insensitively unique, at most 20), else Overall."""

    seen: set[str] = set()
    names: list[str] = []
    for raw in skill_names:
        name = raw.strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return tuple(names[:MAX_DIMENSIONS]) or DEFAULT_DIMENSIONS


AgentSessionState = Literal["prepared", "starting", "in_progress", "completed", "failed"]


class InterviewAgentConfigurationError(RuntimeError):
    """The Interview Agent adapter is missing, does not match the port, or is not allowed here."""


class InterviewAgentError(Exception):
    """Base class. ``code`` is a short machine-readable label that is safe to store and log."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class AgentRejectedError(InterviewAgentError):
    """The agent refused the request itself (400, 422 or another unexpected 4xx). Terminal."""

    def __init__(self, status_code: int, *, field: str | None, message: str | None) -> None:
        super().__init__(f"agent_rejected_{status_code}")
        self.status_code = status_code
        self.field = field
        self.message = message


class AgentNotFoundError(InterviewAgentError):
    """404: the session is unknown, or not prepared when starting it."""

    def __init__(self) -> None:
        super().__init__("agent_not_found")


class AgentAuthError(InterviewAgentError):
    """401 or 403: the API key was refused."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"agent_auth_{status_code}")
        self.status_code = status_code


class AgentUnavailableError(InterviewAgentError):
    """No usable response: timeout, connection failure, 429, 5xx or an unparseable body."""


@dataclass(frozen=True, slots=True)
class ResumeFile:
    filename: str
    content_type: str
    data: bytes

    def __repr__(self) -> str:
        return f"ResumeFile(filename=****, content_type={self.content_type!r}, data=****)"


@dataclass(frozen=True, slots=True)
class PrepareRequest:
    candidate_id: str
    job_description: str
    candidate_profile_text: str
    resume_file: ResumeFile | None
    meeting_link: str
    languages: tuple[str, ...] = INTERVIEW_LANGUAGES
    # The agent requires ``behavior`` and ``evaluation_criteria``: the session length (whole
    # minutes, 1-240) and the scored dimensions (1-20 unique names, scored 1-5).
    time_limit_minutes: int = DEFAULT_TIME_LIMIT_MINUTES
    dimensions: tuple[str, ...] = DEFAULT_DIMENSIONS
    question_kinds: tuple[str, ...] = QUESTION_KINDS

    def to_json(self) -> dict[str, Any]:
        resume = None
        if self.resume_file is not None:
            resume = {
                "filename": self.resume_file.filename,
                "content_type": self.resume_file.content_type,
                "data": base64.b64encode(self.resume_file.data).decode("ascii"),
            }
        return {
            "candidate_id": self.candidate_id,
            "job_description": self.job_description,
            "candidate_profile_text": self.candidate_profile_text,
            "resume_file": resume,
            "meeting_link": self.meeting_link,
            "languages": list(self.languages),
            "behavior": {
                "question_kinds": list(self.question_kinds),
                "time_limit_minutes": self.time_limit_minutes,
            },
            "evaluation_criteria": {
                "dimensions": [
                    {"name": name, "scale_lower": SCORE_LOWER, "scale_upper": SCORE_UPPER}
                    for name in self.dimensions
                ]
            },
        }

    def __repr__(self) -> str:
        # Job and candidate text, the CV and the meeting link stay out of logs and tracebacks.
        return f"PrepareRequest(candidate_id={self.candidate_id!r}, ...)"


class _Response(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class PreparedSession(_Response):
    session_id: str = Field(min_length=1, max_length=255)
    system_instruction: str = ""
    questions: list[Any] = Field(default_factory=list)


class StartedSession(_Response):
    bot_id: str = Field(min_length=1, max_length=255)


class SessionStatus(_Response):
    session_id: str
    state: AgentSessionState
    bot_id: str | None = None
    failure_reason: str | None = None


@runtime_checkable
class InterviewAgentPort(Protocol):
    async def prepare(self, request: PrepareRequest) -> PreparedSession: ...

    async def start(self, session_id: str) -> StartedSession: ...

    async def status(self, session_id: str) -> SessionStatus: ...

    async def report(self, session_id: str) -> dict[str, Any] | None:
        """The report document, or ``None`` while the agent answers 404."""
        ...


def validate_interview_agent(candidate: object) -> InterviewAgentPort:
    """Shape check for an injected adapter."""

    if not isinstance(candidate, InterviewAgentPort):
        raise InterviewAgentConfigurationError(
            "the injected Interview Agent adapter does not implement InterviewAgentPort"
        )
    return candidate


def _detail(body: Any) -> tuple[str | None, str | None]:
    """``{"detail": {"field", "message"}}`` from a 400; tolerant of FastAPI's 422 list form."""

    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        field_name = detail.get("field")
        message = detail.get("message")
        return (
            str(field_name)[:200] if field_name is not None else None,
            str(message)[:1000] if message is not None else None,
        )
    if isinstance(detail, list) and detail and isinstance(detail[0], dict):
        location = detail[0].get("loc")
        message = detail[0].get("msg")
        loc = ".".join(str(part) for part in location) if isinstance(location, list) else None
        return (loc[:200] if loc else None, str(message)[:1000] if message else None)
    return None, None


class HttpInterviewAgent:
    """HTTP adapter. The API key is read by name on every call, so rotation needs no restart."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str,
        secrets: SecretProviderPort,
        api_key_secret: str,
        credential: OutboundCredential | None = None,
    ) -> None:
        self._client = client
        self._base = base_url.rstrip("/") + "/api/interviews"
        self._api_key: Callable[[], str] = lambda: secrets.get(api_key_secret).reveal()
        # Workload identity (V2 task 4.1). Without one, the legacy ``X-API-Key`` is sent.
        self._credential = credential

    async def _auth_headers(self) -> dict[str, str]:
        if self._credential is None:
            return {API_KEY_HEADER: self._api_key()}
        try:
            return await self._credential.headers()
        except WorkloadTokenUnavailable as exc:
            raise AgentUnavailableError(f"workload_{exc.code}") from None

    async def prepare(self, request: PrepareRequest) -> PreparedSession:
        response = await self._send("POST", "/prepare", request.to_json())
        # 400 is the agreed validation error; 401/403/429 were handled by ``_send``.
        self._reject_other_4xx(response)
        return _parse(PreparedSession, response)

    async def start(self, session_id: str) -> StartedSession:
        response = await self._send(
            "POST", f"/{quote(session_id, safe='')}/start", {"questions": None}
        )
        if response.status_code == 404:
            raise AgentNotFoundError()
        self._reject_other_4xx(response)
        return _parse(StartedSession, response)

    async def status(self, session_id: str) -> SessionStatus:
        response = await self._send("GET", f"/{quote(session_id, safe='')}/status", None)
        if response.status_code == 404:
            raise AgentNotFoundError()
        self._reject_other_4xx(response)
        return _parse(SessionStatus, response)

    async def report(self, session_id: str) -> dict[str, Any] | None:
        response = await self._send("GET", f"/{quote(session_id, safe='')}/report", None)
        if response.status_code == 404:
            return None
        self._reject_other_4xx(response)
        if response.status_code != 200:
            raise AgentUnavailableError(f"http_{response.status_code}")
        body = _json(response)
        if not isinstance(body, dict):
            raise AgentUnavailableError("invalid_report")
        return body

    async def _send(self, method: str, path: str, body: dict[str, Any] | None) -> httpx.Response:
        headers = {**(await self._auth_headers()), "Accept": "application/json"}
        try:
            if body is None:
                response = await self._client.request(method, self._base + path, headers=headers)
            else:
                response = await self._client.request(
                    method,
                    self._base + path,
                    headers={**headers, "Content-Type": "application/json"},
                    content=json.dumps(body, separators=(",", ":")).encode("utf-8"),
                )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise AgentUnavailableError(f"transport_{type(exc).__name__}") from exc
        if response.status_code in (401, 403):
            if response.status_code == 401 and self._credential is not None:
                self._credential.refused()
            raise AgentAuthError(response.status_code)
        if response.status_code == 429 or response.status_code >= 500:
            raise AgentUnavailableError(f"http_{response.status_code}")
        return response

    @staticmethod
    def _reject_other_4xx(response: httpx.Response) -> None:
        if 400 <= response.status_code < 500:
            field_name, message = _detail(_json(response))
            raise AgentRejectedError(response.status_code, field=field_name, message=message)


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except (ValueError, json.JSONDecodeError):
        return None


def _parse[M: _Response](model: type[M], response: httpx.Response) -> M:
    if response.status_code != 200:
        raise AgentUnavailableError(f"http_{response.status_code}")
    try:
        return model.model_validate(_json(response))
    except ValidationError as exc:
        raise AgentUnavailableError("invalid_response") from exc


@dataclass
class _LocalSession:
    session_id: str
    state: AgentSessionState
    questions: int
    bot_id: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None


@dataclass
class LocalInterviewAgent:
    """In-process fake for local runs. Refused in staging and production.

    ``start`` moves a session to ``in_progress``; after ``complete_after_seconds`` the session
    reports ``completed`` and a synthetic report becomes available. Sessions live in memory, so a
    worker restart forgets them and the scheduler sees ``agent_session_lost``.
    """

    environment: Environment
    complete_after_seconds: float = 60.0
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    sessions: dict[str, _LocalSession] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.environment in PRODUCTION_LIKE_ENVIRONMENTS:
            raise InterviewAgentConfigurationError(
                "the local Interview Agent is forbidden in this environment"
            )

    async def prepare(self, request: PrepareRequest) -> PreparedSession:
        for name, value in (
            ("job_description", request.job_description),
            ("candidate_profile_text", request.candidate_profile_text),
            ("meeting_link", request.meeting_link),
        ):
            if not value.strip():
                raise AgentRejectedError(400, field=name, message="must not be empty")
        session_id = f"local-{uuid4().hex}"
        questions = [
            "Walk me through your most recent role.",
            "Which project best shows the skills this role needs?",
            "What would you want to learn in your first three months?",
        ]
        self.sessions[session_id] = _LocalSession(session_id, "prepared", len(questions))
        return PreparedSession(
            session_id=session_id,
            system_instruction="Local fake interviewer.",
            questions=list(questions),
        )

    async def start(self, session_id: str) -> StartedSession:
        session = self.sessions.get(session_id)
        if session is None:
            raise AgentNotFoundError()
        if session.state == "prepared":
            session.state = "in_progress"
            session.bot_id = f"local-bot-{uuid4().hex[:12]}"
            session.started_at = self.clock()
        assert session.bot_id is not None
        return StartedSession(bot_id=session.bot_id)

    async def status(self, session_id: str) -> SessionStatus:
        session = self.sessions.get(session_id)
        if session is None:
            raise AgentNotFoundError()
        self._advance(session)
        return SessionStatus(
            session_id=session.session_id, state=session.state, bot_id=session.bot_id
        )

    async def report(self, session_id: str) -> dict[str, Any] | None:
        session = self.sessions.get(session_id)
        if session is None:
            return None
        self._advance(session)
        if session.state != "completed" or session.completed_at is None:
            return None
        return {
            "session_id": session.session_id,
            "generated_by": "local-interview-agent",
            "questions_asked": session.questions,
            "summary": "Synthetic report from the local fake Interview Agent.",
            "completed_at": session.completed_at.isoformat(),
        }

    def _advance(self, session: _LocalSession) -> None:
        if session.state != "in_progress" or session.started_at is None:
            return
        if (self.clock() - session.started_at).total_seconds() >= self.complete_after_seconds:
            session.state = "completed"
            session.completed_at = self.clock()


@dataclass(frozen=True, slots=True)
class SelectedInterviewAgent:
    agent: InterviewAgentPort
    # The HTTP client the selector created, which the container must close; ``None`` otherwise.
    owned_client: httpx.AsyncClient | None


def require_interview_agent(
    agent: InterviewAgentPort | None,
    *,
    settings: Settings,
    secrets: SecretProviderPort,
    credential: OutboundCredential | None = None,
) -> SelectedInterviewAgent:
    """Select the Interview Agent adapter, failing closed.

    - an injected instance is shape-checked and used as is;
    - ``interview_agent_backend = "local"`` selects :class:`LocalInterviewAgent` (local/test only);
    - ``injected`` without an instance builds :class:`HttpInterviewAgent` for
      ``interview_agent_base_url``, which must be HTTPS in staging and production.
    """

    if agent is not None:
        return SelectedInterviewAgent(validate_interview_agent(agent), None)
    if settings.interview_agent_backend == "local":
        return SelectedInterviewAgent(
            LocalInterviewAgent(
                environment=settings.environment,
                complete_after_seconds=settings.local_interview_agent_complete_after_seconds,
            ),
            None,
        )
    if settings.environment in PRODUCTION_LIKE_ENVIRONMENTS and not (
        settings.interview_agent_base_url.startswith("https://")
    ):
        raise InterviewAgentConfigurationError("interview_agent_base_url must use https")
    # The Interview Agent is this platform's own service: it receives the trace context.
    client = instrumented_client(
        timeout=httpx.Timeout(settings.interview_agent_timeout_seconds), propagate=True
    )
    return SelectedInterviewAgent(
        HttpInterviewAgent(
            client,
            base_url=settings.interview_agent_base_url,
            secrets=secrets,
            api_key_secret=settings.interview_agent_api_key_secret,
            credential=credential,
        ),
        client,
    )
