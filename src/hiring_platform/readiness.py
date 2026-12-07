"""Non-mutating readiness probes and the readiness report (V2 task 12.1, P5-REQ-073 criterion 4).

Mirrors AI HRMS ``docs/runtime-composition.md`` (Readiness):

* every probe is non-mutating. It never sends, writes, enqueues or starts anything and never
  touches candidate data. The probes are the database's Alembic revision, Secrets Manager
  ``DescribeSecret`` for the declared secret names (never a value read), S3 ``HeadBucket``, Novu
  ``GET /v1/integrations`` and the workload identity provider's JWKS;
* each probe runs under its own timeout and all run concurrently. Results are cached for
  ``readiness_cache_seconds`` and concurrent callers share one run, so a burst of probes from a
  load balancer is one round of dependency calls;
* a failure is reported as a fixed code and a static detail. A dependency's error message is never
  included, because provider errors can quote request content. The exception class goes to the
  log as ``readiness_probe_failed``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from hiring_platform.observability.telemetry import instruments
from hiring_platform.persistence.database import DatabaseReadinessError

logger = logging.getLogger("hiring_platform.readiness")


class ReadinessFailureCode(StrEnum):
    """The closed failure vocabulary a readiness report may contain."""

    TIMEOUT = "timeout"
    UNREACHABLE = "unreachable"
    ACCESS_DENIED = "access_denied"
    NOT_FOUND = "not_found"
    MISCONFIGURED = "misconfigured"
    SCHEMA_MISMATCH = "schema_mismatch"
    ERROR = "error"


class ReadinessFailure(RuntimeError):
    """A probe failed for a known reason. ``detail`` must be static text, never provider output."""

    def __init__(self, code: ReadinessFailureCode, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class ProbeTarget:
    """One capability to check: which port, which adapter, and the non-mutating check itself."""

    capability: str
    port: str
    adapter: str
    kind: str
    check: Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class CapabilityResult:
    capability: str
    port: str
    adapter: str
    kind: str
    ready: bool
    latency_ms: int
    failure: ReadinessFailureCode | None = None
    detail: str | None = None

    def as_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "capability": self.capability,
            "port": self.port,
            "adapter": self.adapter,
            "kind": self.kind,
            "status": "ready" if self.ready else "not_ready",
            "latency_ms": self.latency_ms,
        }
        if self.failure is not None:
            document["failure"] = self.failure.value
            document["detail"] = self.detail
        return document


@dataclass(frozen=True, slots=True)
class ReadinessReport:
    environment: str
    checked_at: datetime
    composition: tuple[dict[str, str], ...]
    capabilities: tuple[CapabilityResult, ...]

    @property
    def ready(self) -> bool:
        return all(result.ready for result in self.capabilities)

    def port_checks(self) -> dict[str, str]:
        """``{port: "ok" | "unavailable"}``, the ``/v1/health/ready`` contract. A port with more
        than one capability is ``ok`` only when every one of them is."""

        checks: dict[str, str] = {}
        for result in self.capabilities:
            healthy = result.ready and checks.get(result.port, "ok") == "ok"
            checks[result.port] = "ok" if healthy else "unavailable"
        return checks

    def as_document(self) -> dict[str, Any]:
        return {
            "status": "ready" if self.ready else "not_ready",
            "environment": self.environment,
            "checked_at": self.checked_at.isoformat(),
            "composition": [dict(entry) for entry in self.composition],
            "capabilities": [result.as_document() for result in self.capabilities],
        }


def classify_probe_failure(exc: BaseException) -> tuple[ReadinessFailureCode, str]:
    """Map a probe exception onto the closed vocabulary with a static detail."""

    if isinstance(exc, ReadinessFailure):
        return exc.code, exc.detail
    if isinstance(exc, TimeoutError):
        return ReadinessFailureCode.TIMEOUT, "the probe did not answer in time"
    if isinstance(exc, DatabaseReadinessError):
        return ReadinessFailureCode.SCHEMA_MISMATCH, "database schema does not match this build"
    if isinstance(exc, ConnectionError | OSError):
        return ReadinessFailureCode.UNREACHABLE, "the dependency could not be reached"
    return ReadinessFailureCode.ERROR, "the probe failed"


class ReadinessChecker:
    """Run every probe concurrently, each under a timeout, and cache the report briefly."""

    def __init__(
        self,
        *,
        environment: str,
        targets: Sequence[ProbeTarget],
        composition: Sequence[dict[str, str]],
        timeout_seconds: float,
        cache_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._environment = environment
        self._targets = tuple(targets)
        self._composition = tuple(composition)
        self._timeout = timeout_seconds
        self._cache_seconds = cache_seconds
        self._clock = clock
        self._cached: tuple[float, ReadinessReport] | None = None
        self._running: asyncio.Task[ReadinessReport] | None = None

    @property
    def targets(self) -> tuple[ProbeTarget, ...]:
        return self._targets

    async def report(self) -> ReadinessReport:
        if self._cached is not None and self._clock() - self._cached[0] < self._cache_seconds:
            return self._cached[1]
        # Concurrent callers share one run rather than each probing every dependency.
        if self._running is None or self._running.done():
            self._running = asyncio.create_task(self._run())
        report = await asyncio.shield(self._running)
        self._cached = (self._clock(), report)
        return report

    async def _run(self) -> ReadinessReport:
        results = await asyncio.gather(*(self._probe(target) for target in self._targets))
        return ReadinessReport(
            environment=self._environment,
            checked_at=datetime.now(UTC),
            composition=self._composition,
            capabilities=tuple(results),
        )

    async def _probe(self, target: ProbeTarget) -> CapabilityResult:
        started = time.perf_counter()
        try:
            await asyncio.wait_for(target.check(), timeout=self._timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - every probe failure becomes a fixed code
            code, detail = classify_probe_failure(exc)
            logger.warning(
                "readiness_probe_failed",
                extra={
                    "capability": target.capability,
                    "failure": code.value,
                    "exception_type": type(exc).__name__,
                },
            )
            result = CapabilityResult(
                capability=target.capability,
                port=target.port,
                adapter=target.adapter,
                kind=target.kind,
                ready=False,
                latency_ms=_elapsed_ms(started),
                failure=code,
                detail=detail,
            )
        else:
            result = CapabilityResult(
                capability=target.capability,
                port=target.port,
                adapter=target.adapter,
                kind=target.kind,
                ready=True,
                latency_ms=_elapsed_ms(started),
            )
        instruments().readiness_probe_duration.record(
            time.perf_counter() - started,
            {
                "hiring_platform.capability": target.capability,
                "hiring_platform.readiness.status": "ready" if result.ready else "not_ready",
            },
        )
        return result


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
