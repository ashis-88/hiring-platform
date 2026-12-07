"""Assembles the worker from the application container."""

import socket
import uuid
from datetime import timedelta
from uuid import UUID

from hiring_platform.connectors.reconciliation import Reconciler
from hiring_platform.container import ApplicationContainer
from hiring_platform.cv.service import FetchCVHandler
from hiring_platform.forwarding.service import ForwardApplicationHandler
from hiring_platform.ingestion.pipeline import ProcessRawRecordHandler
from hiring_platform.interviews.events import ProcessOutreachEventHandler
from hiring_platform.interviews.scheduler import InterviewScheduler, SchedulerTiming
from hiring_platform.privacy.retention import RetentionSweeper
from hiring_platform.protection.backfill import DataProtectionBackfill
from hiring_platform.sourcing.poller import SourcingPoller
from hiring_platform.workers.notifier import NotifyOperatorHandler
from hiring_platform.workers.outbox import CommandType, Outbox
from hiring_platform.workers.supervisor import CommandHandler, PeriodicJob, Worker


async def _poll(poller: SourcingPoller, only_tenants: frozenset[UUID] | None) -> None:
    await poller.run_due(only_tenants)


async def _schedule(scheduler: InterviewScheduler, only_tenants: frozenset[UUID] | None) -> None:
    await scheduler.run_due(only_tenants)


async def _reconcile(reconciler: Reconciler, only_tenants: frozenset[UUID] | None) -> None:
    await reconciler.run_due(only_tenants)


async def _backfill(
    backfill: DataProtectionBackfill, only_tenants: frozenset[UUID] | None
) -> None:
    await backfill.run_due(only_tenants)


async def _sweep(sweeper: RetentionSweeper, only_tenants: frozenset[UUID] | None) -> None:
    await sweeper.run_due(only_tenants)


async def _expire_slots(
    container: ApplicationContainer, outbox: Outbox, only_tenants: frozenset[UUID] | None
) -> None:
    for tenant_id in await outbox.tenants():
        if only_tenants is None or tenant_id in only_tenants:
            await container.applications.expire_slots(tenant_id)


def build_worker(
    container: ApplicationContainer,
    *,
    owner: str | None = None,
    only_tenants: frozenset[UUID] | None = None,
) -> Worker:
    settings = container.settings
    outbox = Outbox(
        container.db,
        owner=owner or f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}",
        lease_seconds=settings.worker_lease_seconds,
    )
    handlers: dict[CommandType, CommandHandler] = {
        CommandType.PROCESS_RAW_RECORD: ProcessRawRecordHandler(
            outbox, container.sources, container.applications
        ),
        CommandType.NOTIFY_OPERATOR: NotifyOperatorHandler(outbox, container.notifier),
        CommandType.FETCH_CV: FetchCVHandler(
            outbox, container.sources, container.storage, container.applications
        ),
        CommandType.FORWARD_APPLICATION: ForwardApplicationHandler(
            outbox, container.outreach, container.storage
        ),
        CommandType.PROCESS_OUTREACH_EVENT: ProcessOutreachEventHandler(
            outbox,
            container.outreach_handoff,
            lead=timedelta(minutes=settings.interview_prepare_lead_minutes),
        ),
    }
    periodic: list[tuple[str, PeriodicJob]] = []
    poller = SourcingPoller(container.db, container.sources)
    periodic.append(("sourcing_poller", lambda: _poll(poller, only_tenants)))
    periodic.append(("slot_expiry", lambda: _expire_slots(container, outbox, only_tenants)))
    scheduler = InterviewScheduler(
        container.db,
        container.interview_agent,
        container.outreach_handoff,
        container.storage,
        SchedulerTiming.from_settings(settings),
        outbox.tenants,
        owner=outbox.owner,
        lease_seconds=settings.worker_lease_seconds,
        batch_size=settings.worker_batch_size,
    )
    periodic.append(("interview_scheduler", lambda: _schedule(scheduler, only_tenants)))
    # V2 task 13: provider-side reconciliation for partner connectors with a listing contract.
    periodic.append(
        ("connector_reconciliation", lambda: _reconcile(container.reconciler, only_tenants))
    )
    # V2 task 12: encrypt legacy plaintext / re-encrypt after rotation, then enforce retention.
    backfill = DataProtectionBackfill(
        container.db,
        container.storage,
        outbox.tenants,
        batch_size=settings.data_protection_backfill_batch_size,
    )
    periodic.append(("data_protection_backfill", lambda: _backfill(backfill, only_tenants)))
    if settings.retention_sweep_enabled:
        sweeper = RetentionSweeper(
            container.db,
            container.storage,
            outbox.tenants,
            batch_size=settings.retention_batch_size,
            interval=timedelta(minutes=settings.retention_sweep_interval_minutes),
        )
        periodic.append(("retention_sweep", lambda: _sweep(sweeper, only_tenants)))
    return Worker(
        outbox,
        handlers,
        periodic,
        batch_size=settings.worker_batch_size,
        only_tenants=only_tenants,
    )
