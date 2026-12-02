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
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Protocol
from uuid import UUID

from hiring_platform.security.workload_identity import acting_for_tenant
from hiring_platform.workers.errors import (
    DeferCommand,
    PermanentCommandError,
    RetryableCommandError,
)
from hiring_platform.workers.notifier import queue_operator_notification
from hiring_platform.workers.outbox import ClaimedCommand, CommandType, LeaseLostError, Outbox

logger = logging.getLogger("hiring_platform.worker")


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

    async def tick(self) -> TickResult:
        for name, job in self.periodic:
            try:
                await job()
            except Exception as exc:  # noqa: BLE001 - one failing job must not stop the others
                logger.error(
                    "periodic_job_failed", extra={"job": name, "exception_type": type(exc).__name__}
                )
        result = TickResult()
        for tenant_id in await self._tenants():
            await self._drain(tenant_id, result)
        return result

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
        handler = self.handlers[command.command_type]
        try:
            # Outbound workload calls made by the handler name this tenant (V2 task 4.1).
            with acting_for_tenant(command.tenant_id):
                await handler(command)
        except LeaseLostError:
            logger.warning("lease_lost", extra={"command_type": command.command_type.value})
        except DeferCommand as exc:
            result.deferred += 1
            await self._safely(
                self.outbox.release(
                    command, delay=timedelta(seconds=exc.seconds), reason=exc.reason
                )
            )
        except PermanentCommandError as exc:
            result.dead_lettered += 1
            await self._safely(self.outbox.dead_letter(command, exc.reason))
            await self._notify_dead_letter(command, exc.reason)
        except Exception as exc:  # noqa: BLE001 - unknown failures are treated as temporary
            reason = exc.reason if isinstance(exc, RetryableCommandError) else type(exc).__name__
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
            else:
                result.retried += 1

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
