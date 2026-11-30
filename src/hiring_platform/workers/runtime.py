"""Assembles the worker from the application container."""

import socket
import uuid
from uuid import UUID

from hiring_platform.container import ApplicationContainer
from hiring_platform.cv.service import FetchCVHandler
from hiring_platform.ingestion.pipeline import ProcessRawRecordHandler
from hiring_platform.workers.notifier import NotifyOperatorHandler
from hiring_platform.workers.outbox import CommandType, Outbox
from hiring_platform.workers.supervisor import CommandHandler, PeriodicJob, Worker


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
    }
    periodic: list[tuple[str, PeriodicJob]] = []
    return Worker(
        outbox,
        handlers,
        periodic,
        batch_size=settings.worker_batch_size,
        only_tenants=only_tenants,
    )
