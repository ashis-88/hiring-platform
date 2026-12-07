"""The worker loop: periodic jobs plus outbox draining, tenant by tenant.

Each tick runs every periodic job (sourcing poller, slot expiry) and then drains due outbox
commands. Handler outcomes map to outbox actions:

- returns normally: the handler completed the command inside ``Outbox.fenced``;
- :class:`RetryableCommandError` or any unexpected exception: retry, dead-letter when exhausted;
- :class:`PermanentCommandError`: dead-letter now;
- :class:`DeferCommand`: release without consuming an attempt;
- :class:`LeaseLostError`: another worker took over; drop the result.

A dead-lettered command queues an operator notification (except for notification commands
themselves, which would loop).

Telemetry (V2 task 12.1): every tick and periodic job is a span and a duration measurement. Every
command runs in a CONSUMER span whose parent is the trace context stored when it was enqueued, so
a request and the work it queued are one trace. The command counter, the handling duration and
the queue age (claim time minus the time the command became due) are recorded per command type
and outcome. Span attributes are the command type, the attempt number and closed outcome codes;
command ids, tenant ids, payloads and failure reasons are not recorded.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from opentelemetry.context import Context
from opentelemetry.trace import Span, SpanKind, Status, StatusCode

from hiring_platform.observability.telemetry import extract_trace_context, instruments, tracer
from hiring_platform.security.workload_identity import acting_for_tenant
from hiring_platform.workers.errors import (
    DeferCommand,
    PermanentCommandError,
    RetryableCommandError,
)
from hiring_platform.workers.notifier import queue_operator_notification
from hiring_platform.workers.outbox import ClaimedCommand, CommandType, LeaseLostError, Outbox

logger = logging.getLogger("hiring_platform.worker")

OUTBOX_MESSAGING_SYSTEM = "hiring_platform.outbox"


class CommandHandler(Protocol):
    async def __call__(self, command: ClaimedCommand) -> None: ...


PeriodicJob = Callable[[], Awaitable[None]]


@dataclass
class TickResult:
    processed: int = 0
    retried: int = 0
    dead_lettered: int = 0
    deferred: int = 0


@dataclass
class Worker:
    outbox: Outbox
    handlers: Mapping[CommandType, CommandHandler]
    periodic: list[tuple[str, PeriodicJob]] = field(default_factory=list)
    batch_size: int = 20
    # Restricts the worker to some tenants (tests, or sharding tenants across workers).
    only_tenants: frozenset[UUID] | None = None
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    # Monotonic time the worker was built and the last tick finished; read by the health server.
    started_at: float = field(init=False)
    last_tick_finished_at: float | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self.started_at = self.clock()

    async def tick(self) -> TickResult:
        started = time.perf_counter()
        outcome = "completed"
        # Each tick is its own trace: it is not caused by any one request.
        with tracer().start_as_current_span(
            "worker.tick", context=Context(), kind=SpanKind.INTERNAL
        ) as span:
            try:
                for name, job in self.periodic:
                    await self._run_job(name, job)
                result = TickResult()
                for tenant_id in await self._tenants():
                    await self._drain(tenant_id, result)
                span.set_attribute("hiring_platform.worker.processed", result.processed)
                return result
            except Exception as exc:
                outcome = "failed"
                span.set_attribute("error.type", type(exc).__qualname__)
                span.set_status(Status(StatusCode.ERROR))
                raise
            finally:
                instruments().worker_tick_duration.record(
                    time.perf_counter() - started, {"hiring_platform.outcome": outcome}
                )
                if outcome == "completed":
                    self.last_tick_finished_at = self.clock()

    async def drain(self) -> TickResult:
        """Run outbox commands until none are due (periodic jobs are not run)."""

        total = TickResult()
        while True:
            result = TickResult()
            for tenant_id in await self._tenants():
                await self._drain(tenant_id, result)
            for name in ("processed", "retried", "dead_lettered", "deferred"):
                setattr(total, name, getattr(total, name) + getattr(result, name))
            if result.processed == 0:
                return total

    async def run_forever(self, stop: asyncio.Event, interval_seconds: float) -> None:
        while not stop.is_set():
            await self.tick()
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
            except TimeoutError:
                continue

    def seconds_since_progress(self) -> float:
        """Seconds since the last completed tick (or since start, before the first one)."""

        reference = (
            self.last_tick_finished_at if self.last_tick_finished_at is not None else self.started_at
        )
        return max(0.0, self.clock() - reference)

    async def _run_job(self, name: str, job: PeriodicJob) -> None:
        started = time.perf_counter()
        outcome = "completed"
        with tracer().start_as_current_span(
            f"worker.job {name}",
            kind=SpanKind.INTERNAL,
            attributes={"hiring_platform.worker.job": name},
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                await job()
            except Exception as exc:  # noqa: BLE001 - one failing job must not stop the others
                outcome = "failed"
                span.set_attribute("error.type", type(exc).__qualname__)
                span.set_status(Status(StatusCode.ERROR))
                logger.error(
                    "periodic_job_failed", extra={"job": name, "exception_type": type(exc).__name__}
                )
            finally:
                instruments().worker_job_duration.record(
                    time.perf_counter() - started,
                    {"hiring_platform.worker.job": name, "hiring_platform.outcome": outcome},
                )

    async def _tenants(self) -> list[UUID]:
        tenants = await self.outbox.tenants()
        if self.only_tenants is None:
            return tenants
        return [t for t in tenants if t in self.only_tenants]

    async def _drain(self, tenant_id: UUID, result: TickResult) -> None:
        while True:
            commands = await self.outbox.claim(
                tenant_id, limit=self.batch_size, types=frozenset(self.handlers)
            )
            if not commands:
                return
            for command in commands:
                await self._run(command, result)
                result.processed += 1

    async def _run(self, command: ClaimedCommand, result: TickResult) -> None:
        command_type = command.command_type.value
        if command.due_at is not None:
            instruments().outbox_queue_age.record(
                max(0.0, (datetime.now(UTC) - command.due_at).total_seconds()),
                {"hiring_platform.command_type": command_type},
            )
        started = time.perf_counter()
        with tracer().start_as_current_span(
            f"outbox.process {command_type}",
            context=extract_trace_context(command.trace_context),
            kind=SpanKind.CONSUMER,
            attributes={
                "messaging.system": OUTBOX_MESSAGING_SYSTEM,
                "messaging.operation.type": "process",
                "messaging.destination.name": command_type,
                "hiring_platform.command_type": command_type,
                "hiring_platform.attempt": command.attempts,
            },
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            outcome = await self._handle(command, result, span)
            span.set_attribute("hiring_platform.outcome", outcome)
        attributes = {
            "hiring_platform.command_type": command_type,
            "hiring_platform.outcome": outcome,
        }
        instruments().outbox_commands.add(1, attributes)
        instruments().outbox_command_duration.record(time.perf_counter() - started, attributes)

    async def _handle(self, command: ClaimedCommand, result: TickResult, span: Span) -> str:
        handler = self.handlers[command.command_type]
        try:
            # Outbound workload calls made by the handler name this tenant (V2 task 4.1).
            with acting_for_tenant(command.tenant_id):
                await handler(command)
            return "completed"
        except LeaseLostError:
            logger.warning("lease_lost", extra={"command_type": command.command_type.value})
            return "lease_lost"
        except DeferCommand as exc:
            result.deferred += 1
            await self._safely(
                self.outbox.release(
                    command, delay=timedelta(seconds=exc.seconds), reason=exc.reason
                )
            )
            return "deferred"
        except PermanentCommandError as exc:
            result.dead_lettered += 1
            span.set_attribute("error.type", "permanent")
            span.set_status(Status(StatusCode.ERROR))
            await self._safely(self.outbox.dead_letter(command, exc.reason))
            await self._notify_dead_letter(command, exc.reason)
            return "dead_lettered"
        except Exception as exc:  # noqa: BLE001 - unknown failures are treated as temporary
            reason = exc.reason if isinstance(exc, RetryableCommandError) else type(exc).__name__
            span.set_attribute(
                "error.type",
                "retryable" if isinstance(exc, RetryableCommandError) else type(exc).__qualname__,
            )
            span.set_status(Status(StatusCode.ERROR))
            logger.warning(
                "command_failed",
                extra={
                    "command_type": command.command_type.value,
                    "attempts": command.attempts,
                    "reason_code": reason[:200],
                },
            )
            dead = await self._safely(self.outbox.retry_or_dead_letter(command, reason))
            if dead:
                result.dead_lettered += 1
                await self._notify_dead_letter(command, reason)
                return "dead_lettered"
            result.retried += 1
            return "retried"

    async def _notify_dead_letter(self, command: ClaimedCommand, reason: str) -> None:
        if command.command_type is CommandType.NOTIFY_OPERATOR:
            return
        async with self.outbox.database.tenant_transaction(command.tenant_id) as session:
            await queue_operator_notification(
                session,
                tenant_id=command.tenant_id,
                category="command_dead_lettered",
                subject=str(command.id),
                details={"command_type": command.command_type.value, "reason": reason[:500]},
                correlation_id=command.correlation_id,
            )

    @staticmethod
    async def _safely[T](action: Awaitable[T]) -> T | None:
        try:
            return await action
        except LeaseLostError:
            logger.warning("lease_lost_on_settle")
            return None
