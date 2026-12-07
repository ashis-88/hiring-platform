"""Tracing and metrics: propagation, HTTP in/out instrumentation, worker command spans and log
correlation (V2 task 12.1, P5-REQ-006 criteria 3 and 4)."""

import json
import logging
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.trace import SpanKind, StatusCode

from hiring_platform.config import Settings
from hiring_platform.observability.http import TelemetryMiddleware, TracingTransport
from hiring_platform.observability.telemetry import (
    configure_telemetry,
    extract_trace_context,
    inject_trace_context,
    tracer,
)
from hiring_platform.security.redaction import RedactingJsonFormatter
from hiring_platform.workers.errors import PermanentCommandError
from hiring_platform.workers.outbox import ClaimedCommand, CommandType
from hiring_platform.workers.supervisor import TickResult, Worker
from tests.telemetry_support import Recorded, recorded  # noqa: F401 - fixture

TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


def test_inject_is_empty_without_a_span() -> None:
    assert inject_trace_context() == {}


def test_extract_ignores_foreign_and_oversized_keys(recorded: Recorded) -> None:
    context = extract_trace_context(
        {"traceparent": TRACEPARENT, "baggage": "user=alice", "tracestate": "x" * 600}
    )
    with tracer().start_as_current_span("child", context=context):
        injected = inject_trace_context()
    assert set(injected) == {"traceparent"}
    assert injected["traceparent"].split("-")[1] == "0af7651916cd43dd8448eb211c80319c"


def test_inject_round_trips_the_current_span(recorded: Recorded) -> None:
    with tracer().start_as_current_span("parent") as span:
        carrier = inject_trace_context()
    restored = extract_trace_context(carrier)
    with tracer().start_as_current_span("child", context=restored):
        pass
    child = recorded.finished("child")[0]
    assert child.parent is not None
    assert child.parent.span_id == span.get_span_context().span_id


def test_configure_telemetry_none_installs_nothing() -> None:
    handle = configure_telemetry(Settings(_env_file=None), runtime="api")  # type: ignore[call-arg]
    assert handle.exporter == "none"
    assert handle.descriptor == {"port": "telemetry", "kind": "none", "name": "none"}


def test_otlp_requires_an_endpoint() -> None:
    with pytest.raises(ValueError, match="OTLP_ENDPOINT"):
        Settings(_env_file=None, telemetry_exporter="otlp")  # type: ignore[call-arg]



def _client(propagate: bool, seen: list[httpx.Request], status: int = 200) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json={})

    return httpx.AsyncClient(
        transport=TracingTransport(httpx.MockTransport(handler), propagate=propagate)
    )


async def test_outbound_calls_to_own_services_carry_traceparent(recorded: Recorded) -> None:
    seen: list[httpx.Request] = []
    async with _client(True, seen) as client:
        with tracer().start_as_current_span("caller"):
            await client.get("https://outreach.example/v1/records/abc?email=x@example.com")
    assert "traceparent" in seen[0].headers
    span = recorded.finished("GET")[0]
    assert span.kind is SpanKind.CLIENT
    assert span.attributes is not None
    assert span.attributes["server.address"] == "outreach.example"
    # The path and query are never recorded.
    recorded_values = [str(value) for value in span.attributes.values()]
    assert all("abc" not in value and "x@example.com" not in value for value in recorded_values)
    points = recorded.points("http.client.request.duration")
    assert points and points[0].attributes["http.response.status_code"] == 200


async def test_third_parties_receive_no_trace_context(recorded: Recorded) -> None:
    seen: list[httpx.Request] = []
    async with _client(False, seen, status=503) as client:
        with tracer().start_as_current_span("caller"):
            await client.get("https://partner.example/search?q=python")
    assert "traceparent" not in seen[0].headers
    span = recorded.finished("GET")[0]
    assert span.status.status_code is StatusCode.ERROR
    assert span.attributes is not None and span.attributes["error.type"] == "503"


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/candidates/{candidate_id}")
    async def candidate(candidate_id: str) -> dict[str, str]:
        return {"id": candidate_id}

    @app.get("/ready")
    async def ready() -> dict[str, str]:
        return {"status": "ready"}

    app.add_middleware(TelemetryMiddleware)
    return app


def test_inbound_requests_continue_the_callers_trace(recorded: Recorded) -> None:
    with TestClient(_app()) as client:
        response = client.get(
            "/v1/candidates/secret-candidate-id?q=1", headers={"traceparent": TRACEPARENT}
        )
    assert response.status_code == 200
    span = recorded.finished("GET /v1/candidates/{candidate_id}")[0]
    assert span.kind is SpanKind.SERVER
    assert format(span.context.trace_id, "032x") == "0af7651916cd43dd8448eb211c80319c"
    assert span.parent is not None and format(span.parent.span_id, "016x") == "b7ad6b7169203331"
    assert span.attributes is not None
    assert span.attributes["http.route"] == "/v1/candidates/{candidate_id}"
    assert all("secret-candidate-id" not in str(value) for value in span.attributes.values())


def test_probe_routes_are_measured_but_not_traced(recorded: Recorded) -> None:
    with TestClient(_app()) as client:
        assert client.get("/ready").status_code == 200
    assert recorded.finished() == []
    points = recorded.points("http.server.request.duration")
    routes = [point.attributes.get("http.route") for point in points]
    assert "/ready" in routes


def _command(
    trace_context: dict[str, str], command_type: CommandType = CommandType.FETCH_CV
) -> ClaimedCommand:
    return ClaimedCommand(
        id=uuid4(),
        tenant_id=uuid4(),
        command_type=command_type,
        payload={},
        attempts=1,
        lease_token=uuid4(),
        correlation_id=uuid4(),
        trace_context=trace_context,
    )


class _SettlingOutbox:
    """Records how the worker settled a command; no database."""

    def __init__(self) -> None:
        self.dead_lettered: list[str] = []
        self.database = self

    async def dead_letter(self, command: ClaimedCommand, reason: str) -> None:
        self.dead_lettered.append(reason)

    def tenant_transaction(self, tenant_id: Any) -> Any:
        raise AssertionError("these tests never queue a dead-letter notification")


async def test_worker_continues_the_enqueuing_trace(recorded: Recorded) -> None:
    with tracer().start_as_current_span("request") as request_span:
        stored = inject_trace_context()

    async def handler(command: ClaimedCommand) -> None:
        return None

    worker = Worker(
        outbox=_SettlingOutbox(),  # type: ignore[arg-type]
        handlers={CommandType.FETCH_CV: handler},
    )
    await worker._run(_command(stored), TickResult())
    span = recorded.finished("outbox.process fetch_cv")[0]
    assert span.kind is SpanKind.CONSUMER
    assert span.context.trace_id == request_span.get_span_context().trace_id
    assert span.attributes is not None and span.attributes["hiring_platform.outcome"] == "completed"
    counted = recorded.points("hiring_platform.outbox.commands")
    assert counted[0].attributes == {
        "hiring_platform.command_type": "fetch_cv",
        "hiring_platform.outcome": "completed",
    }


async def test_permanent_failures_mark_the_span_without_the_reason(recorded: Recorded) -> None:
    outbox = _SettlingOutbox()

    async def handler(command: ClaimedCommand) -> None:
        raise PermanentCommandError("candidate jane@example.com rejected")

    worker = Worker(
        outbox=outbox,  # type: ignore[arg-type]
        handlers={CommandType.NOTIFY_OPERATOR: handler},
    )
    result = TickResult()
    # Notification commands do not queue a further notification, so no transaction is needed.
    await worker._run(_command({}, CommandType.NOTIFY_OPERATOR), result)
    assert result.dead_lettered == 1 and outbox.dead_lettered
    span = recorded.finished("outbox.process notify_operator")[0]
    assert span.status.status_code is StatusCode.ERROR
    assert span.attributes is not None
    assert all("example.com" not in str(value) for value in span.attributes.values())


def test_json_logs_carry_trace_ids(recorded: Recorded) -> None:
    formatter = RedactingJsonFormatter()
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "event", None, None)
    with tracer().start_as_current_span("logged") as span:
        entry = json.loads(formatter.format(record))
    assert entry["trace_id"] == format(span.get_span_context().trace_id, "032x")
    assert entry["span_id"] == format(span.get_span_context().span_id, "016x")
