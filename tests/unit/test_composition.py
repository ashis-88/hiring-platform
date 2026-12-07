"""Production runtime composition, readiness and worker health (V2 task 12.1).

No network and no database: the database probe is replaced, managed adapters are fakes.
"""

import asyncio
import json
from typing import Any

import pytest
from pydantic import ValidationError

from hiring_platform.composition import (
    CompositionRefusedError,
    build_container,
    composition_refusals,
    refusal_message,
)
from hiring_platform.config import Settings
from hiring_platform.cv.storage import InMemoryObjectStorage
from hiring_platform.persistence.database import Database
from hiring_platform.readiness import (
    ProbeTarget,
    ReadinessChecker,
    ReadinessFailure,
    ReadinessFailureCode,
)
from hiring_platform.workers.health import WorkerHealthServer


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


class ReadyDatabase(Database):
    async def probe(self) -> None:
        return None


class FakeKeyWrapper:
    """The shape of V2 task 12's ``KeyWrapperPort`` that this branch composes and probes."""

    adapter_name = "fake-kms"
    readiness_capability = "key_wrapper.describe_key"

    def __init__(self, *, failing: bool = False) -> None:
        self.failing = failing
        self.probes = 0

    @property
    def name(self) -> str:
        return "fake-kms"

    async def wrap(self, plaintext: bytes, context: object) -> bytes:
        raise AssertionError("readiness must not wrap")

    async def unwrap(self, wrapped: bytes, context: object) -> bytes:
        raise AssertionError("readiness must not unwrap")

    def probe(self) -> None:
        self.probes += 1
        if self.failing:
            raise ReadinessFailure(ReadinessFailureCode.ACCESS_DENIED, "kms key: access denied")


# ---- refusals ---------------------------------------------------------------------------------


def test_no_refusals_outside_staging_and_production() -> None:
    assert composition_refusals(settings(environment="test")) == []


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_every_local_backend_and_unexported_telemetry_is_refused_at_once(environment: str) -> None:
    # model_copy skips validation, so the composition rules are checked on their own.
    production_like = settings().model_copy(update={"environment": environment})
    offences = composition_refusals(production_like)
    for name in (
        "SECRET_PROVIDER_BACKEND",
        "OPERATOR_NOTIFIER_BACKEND",
        "OBJECT_STORAGE_BACKEND",
        "SOURCE_API_BACKEND",
        "INTERVIEW_AGENT_BACKEND",
        "KEY_WRAPPER_BACKEND",
    ):
        assert any(f"HIRING_PLATFORM_{name}=local" in offence for offence in offences), name
    assert any("TELEMETRY_EXPORTER" in offence for offence in offences)
    with pytest.raises(CompositionRefusedError) as refused:
        build_container(production_like)
    assert refused.value.offences == tuple(offences)


def test_an_injected_key_wrapper_backend_without_a_wrapper_is_refused() -> None:
    with pytest.raises(CompositionRefusedError, match="KEY_WRAPPER_BACKEND=injected"):
        build_container(settings(environment="test", key_wrapper_backend="injected"))


def test_managed_backends_require_their_settings() -> None:
    with pytest.raises(ValidationError) as missing:
        settings(object_storage_backend="s3", key_wrapper_backend="aws_kms")
    message = refusal_message(missing.value)
    for name in ("AWS_REGION", "S3_BUCKET", "S3_KMS_KEY_ID", "KMS_KEY_ID"):
        assert f"HIRING_PLATFORM_{name}" in message


def test_refusal_messages_never_echo_setting_values() -> None:
    with pytest.raises(ValidationError) as invalid:
        settings(aws_region="not a region s3cr3t")
    assert "s3cr3t" not in refusal_message(invalid.value)


# ---- composition and readiness ----------------------------------------------------------------


async def test_an_injected_key_wrapper_is_composed_and_probed_as_data_protection() -> None:
    active = settings(environment="test", key_wrapper_backend="injected")
    wrapper = FakeKeyWrapper()
    container = build_container(
        active,
        key_wrapper=wrapper,
        object_storage=InMemoryObjectStorage(),
        database=ReadyDatabase(active),
    )
    try:
        assert {"port": "key_wrapper", "kind": "injected", "name": "fake-kms"} in (
            container.composition()
        )
        report = await container.readiness_report()
        assert report.ready
        assert report.port_checks() == {
            "database": "ok",
            "secret_provider": "ok",
            "object_storage": "ok",
            "data_protection": "ok",
        }
        assert wrapper.probes == 1
        document = report.as_document()
        assert document["status"] == "ready"
        assert {entry["capability"] for entry in document["capabilities"]} >= {
            "database.schema_revision",
            "key_wrapper.describe_key",
        }
    finally:
        await container.close()


async def test_a_failing_probe_reports_a_fixed_code_and_static_detail() -> None:
    active = settings(environment="test", key_wrapper_backend="injected")
    container = build_container(
        active,
        key_wrapper=FakeKeyWrapper(failing=True),
        object_storage=InMemoryObjectStorage(),
        database=ReadyDatabase(active),
    )
    try:
        report = await container.readiness_report()
        assert not report.ready
        assert report.port_checks()["data_protection"] == "unavailable"
        failed = [c for c in report.as_document()["capabilities"] if c["status"] == "not_ready"]
        assert failed == [
            {
                "capability": "key_wrapper.describe_key",
                "port": "data_protection",
                "adapter": "fake-kms",
                "kind": "injected",
                "status": "not_ready",
                "latency_ms": failed[0]["latency_ms"],
                "failure": "access_denied",
                "detail": "kms key: access denied",
            }
        ]
    finally:
        await container.close()


async def test_readiness_times_out_hides_provider_messages_and_shares_one_run() -> None:
    calls = {"hanging": 0, "leaky": 0}

    async def hanging() -> None:
        calls["hanging"] += 1
        await asyncio.sleep(60)

    async def leaky() -> None:
        calls["leaky"] += 1
        raise RuntimeError("provider said: candidate jane@example.com")

    checker = ReadinessChecker(
        environment="test",
        targets=[
            ProbeTarget("slow.check", "slow", "fake", "local", hanging),
            ProbeTarget("leaky.check", "leaky", "fake", "local", leaky),
        ],
        composition=[],
        timeout_seconds=0.05,
        cache_seconds=60,
    )
    first, second = await asyncio.gather(checker.report(), checker.report())
    assert first is second
    assert calls == {"hanging": 1, "leaky": 1}
    results = {result.capability: result for result in first.capabilities}
    assert results["slow.check"].failure is ReadinessFailureCode.TIMEOUT
    assert results["leaky.check"].failure is ReadinessFailureCode.ERROR
    assert "jane" not in json.dumps(first.as_document())
    await checker.report()
    assert calls == {"hanging": 1, "leaky": 1}


# ---- worker health ----------------------------------------------------------------------------


class FakeWorker:
    def __init__(self, elapsed: float) -> None:
        self.elapsed = elapsed

    def seconds_since_progress(self) -> float:
        return self.elapsed


class FakeReport:
    ready = True

    def as_document(self) -> dict[str, Any]:
        return {"status": "ready", "capabilities": []}


class FakeContainer:
    async def readiness_probe(self) -> dict[str, str]:
        return {"database": "ok", "object_storage": "unavailable"}

    async def readiness_report(self) -> FakeReport:
        return FakeReport()


async def http_get(port: int, path: str, method: str = "GET") -> tuple[int, dict[str, Any]]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode("ascii"))
    await writer.drain()
    raw = await reader.read()
    writer.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return status, json.loads(body) if body else {}


@pytest.mark.parametrize(
    ("elapsed", "status", "state"), [(10.0, 200, "ok"), (1000.0, 503, "stale")]
)
async def test_worker_liveness_follows_tick_progress(
    elapsed: float, status: int, state: str
) -> None:
    server = WorkerHealthServer(
        worker=FakeWorker(elapsed),  # type: ignore[arg-type]
        container=FakeContainer(),  # type: ignore[arg-type]
        host="127.0.0.1",
        port=0,
        stale_seconds=900,
    )
    await server.start()
    try:
        assert server.port is not None
        assert await http_get(server.port, "/health/live") == (
            status,
            {"status": state, "seconds_since_progress": int(elapsed)},
        )
    finally:
        await server.close()


async def test_worker_readiness_endpoints_and_unknown_routes() -> None:
    server = WorkerHealthServer(
        worker=FakeWorker(0.0),  # type: ignore[arg-type]
        container=FakeContainer(),  # type: ignore[arg-type]
        host="127.0.0.1",
        port=0,
        stale_seconds=900,
    )
    await server.start()
    try:
        assert server.port is not None
        assert await http_get(server.port, "/health/ready") == (
            503,
            {"status": "unavailable", "checks": {"database": "ok", "object_storage": "unavailable"}},
        )
        assert await http_get(server.port, "/ready") == (
            200,
            {"status": "ready", "capabilities": []},
        )
        assert (await http_get(server.port, "/nope"))[0] == 404
        assert (await http_get(server.port, "/ready", method="POST"))[0] == 405
    finally:
        await server.close()
