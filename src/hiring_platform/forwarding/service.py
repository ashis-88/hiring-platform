"""Forwarding ready applications to the Outreach_Service (Requirement 10).

Recruiter side: ``approve`` (manual-approval jobs) and ``retry`` (after a rejection or failure).
Automatic side: ``queue_if_auto`` runs after every evaluation and queues a forward when an
application in an ``auto`` job becomes ready.

The ``forward_application`` handler works in three steps so no transaction spans the HTTP call:

1. Under the command's lease: check the application is still meant to be sent, honour the global
   pause and the job's daily cap, build and validate the request, store the exact bytes, and mark
   the application ``forwarding``.
2. Send the stored bytes with ``Idempotency-Key: hp-app-{application}-v{version}``. Retries resend
   the same bytes, which the Outreach_Service replays rather than duplicating.
3. Record the outcome and complete the command, fenced by the lease.

Response handling:

=================  =====================================================================
201 (or replay)    ``forwarded``; outreach record and intake IDs stored
422 / other 4xx    ``forward_rejected`` with the field errors; no automatic retry
409                ``forward_rejected`` (idempotency conflict, a bug) and operator notified
401 / 403          forwarding paused for the tenant, operator notified, command deferred
429 / 5xx / none   retried under ``retry-v1``; ``forward_failed`` and operator notified
                   when attempts run out
=================  =====================================================================
"""

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.applications.contracts import ApplicationOut, ApproveResultOut
from hiring_platform.applications.service import ApplicationService
from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.cv.storage import ObjectNotFoundError, ObjectStoragePort
from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import ApplicationStatus, ForwardingMode
from hiring_platform.errors import conflict, not_found
from hiring_platform.forwarding.builder import (
    RequestBuildError,
    build_request,
    request_object_key,
)
from hiring_platform.forwarding.client import OutreachClientPort, OutreachTransportError
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import Application, JobOpening, PlatformFlags
from hiring_platform.protection.cipher import TenantCipher
from hiring_platform.protection.envelope import DecryptionError
from hiring_platform.protection.objects import put_sealed_object, read_object
from hiring_platform.protection.session import committed_cipher
from hiring_platform.workers.errors import DeferCommand, RetryableCommandError
from hiring_platform.workers.notifier import queue_operator_notification
from hiring_platform.workers.outbox import ClaimedCommand, CommandType, Outbox, enqueue

logger = logging.getLogger("hiring_platform.forwarding")

PAUSED_RECHECK_SECONDS = 300.0


def idempotency_key(application_id: UUID, version: int) -> str:
    return f"hp-app-{application_id}-v{version}"


def command_key(application_id: UUID, version: int) -> str:
    return f"forward_application:{application_id}:v{version}"


async def queue_forward(session: AsyncSession, application: Application) -> bool:
    return await enqueue(
        session,
        tenant_id=application.tenant_id,
        command_type=CommandType.FORWARD_APPLICATION,
        payload={
            "application_id": str(application.id),
            "forward_version": application.forward_version,
        },
        idempotency_key=command_key(application.id, application.forward_version),
        correlation_id=application.correlation_id,
    )


async def queue_if_auto(session: AsyncSession, application: Application, job: JobOpening) -> None:
    """``after_evaluation`` hook: auto-mode jobs forward every ready application."""

    if (
        application.status == ApplicationStatus.READY.value
        and job.forwarding_mode == ForwardingMode.AUTO.value
    ):
        await queue_forward(session, application)


async def forwarding_paused(session: AsyncSession) -> bool:
    paused = await session.scalar(select(PlatformFlags.forwarding_paused))
    return bool(paused)


async def set_paused(
    session: AsyncSession, tenant_id: UUID, *, paused: bool, reason: str | None
) -> None:
    now = datetime.now(UTC)
    values = {
        "forwarding_paused": paused,
        "paused_reason": reason if paused else None,
        "paused_at": now if paused else None,
        "updated_at": now,
    }
    await session.execute(
        pg_insert(PlatformFlags)
        .values(tenant_id=tenant_id, **values)
        .on_conflict_do_update(index_elements=["tenant_id"], set_=values)
    )


async def _audit(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    actor: str,
    action: str,
    application_id: UUID,
    outcome: AuditOutcome,
    correlation_id: UUID,
    details: dict[str, Any],
) -> None:
    await AuditRecorder(session, tenant_id).record(
        AuditEntry(
            actor=actor,
            action=action,
            subject_type="application",
            subject_id=str(application_id),
            outcome=outcome,
            correlation_id=correlation_id,
            details=details,
        )
    )


@dataclass
class ForwardingService:
    """Recruiter and operator actions."""

    database: Database
    applications: ApplicationService

    async def approve(self, actor: Actor, application_ids: tuple[UUID, ...]) -> ApproveResultOut:
        approved: list[UUID] = []
        skipped: list[dict[str, str]] = []
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            for application_id in dict.fromkeys(application_ids):
                application = await session.scalar(
                    select(Application).where(Application.id == application_id).with_for_update()
                )
                if application is None:
                    skipped.append({"id": str(application_id), "reason": "not_found"})
                    continue
                if application.status != ApplicationStatus.READY.value:
                    skipped.append(
                        {"id": str(application_id), "reason": f"status_{application.status}"}
                    )
                    continue
                now = datetime.now(UTC)
                await session.execute(
                    update(Application)
                    .where(Application.id == application_id)
                    .values(
                        status=ApplicationStatus.APPROVED.value,
                        approved_by=actor.label,
                        approved_at=now,
                        version=Application.version + 1,
                        updated_at=now,
                    )
                )
                await queue_forward(session, application)
                await _audit(
                    session,
                    actor.tenant_id,
                    actor=actor.label,
                    action="application.approved",
                    application_id=application_id,
                    outcome=AuditOutcome.SUCCEEDED,
                    correlation_id=actor.correlation_id,
                    details={"forward_version": application.forward_version},
                )
                approved.append(application_id)
        return ApproveResultOut(approved=tuple(approved), skipped=tuple(skipped))

    async def retry(self, actor: Actor, application_id: UUID) -> ApplicationOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            application = await session.scalar(
                select(Application).where(Application.id == application_id).with_for_update()
            )
            if application is None:
                raise not_found("application")
            if application.status not in {
                ApplicationStatus.FORWARD_REJECTED.value,
                ApplicationStatus.FORWARD_FAILED.value,
            }:
                raise conflict("not_retryable", "Only rejected or failed forwards can be retried.")
            version = application.forward_version + 1
            await session.execute(
                update(Application)
                .where(Application.id == application_id)
                .values(
                    status=ApplicationStatus.INCOMPLETE.value,
                    forward_version=version,
                    version=Application.version + 1,
                    updated_at=datetime.now(UTC),
                )
            )
            evaluated = await self.applications.evaluate(session, application_id, force=True)
            if evaluated.status == ApplicationStatus.READY.value:
                # The recruiter asked for this retry, which is the approval.
                now = datetime.now(UTC)
                await session.execute(
                    update(Application)
                    .where(Application.id == application_id)
                    .values(
                        status=ApplicationStatus.APPROVED.value,
                        approved_by=actor.label,
                        approved_at=now,
                        version=Application.version + 1,
                    )
                )
                await queue_forward(session, evaluated)
            await _audit(
                session,
                actor.tenant_id,
                actor=actor.label,
                action="application.forward_retried",
                application_id=application_id,
                outcome=AuditOutcome.SUCCEEDED,
                correlation_id=actor.correlation_id,
                details={"forward_version": version},
            )
            return await self.applications._load(session, application_id)

    async def resume(self, actor: Actor) -> None:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            await set_paused(session, actor.tenant_id, paused=False, reason=None)
            await AuditRecorder(session, actor.tenant_id).record(
                AuditEntry(
                    actor=actor.label,
                    action="forwarding.resumed",
                    subject_type="platform",
                    subject_id="forwarding",
                    outcome=AuditOutcome.SUCCEEDED,
                    correlation_id=actor.correlation_id,
                )
            )


class ForwardApplicationHandler:
    command_type = CommandType.FORWARD_APPLICATION

    def __init__(
        self, outbox: Outbox, client: OutreachClientPort, storage: ObjectStoragePort
    ) -> None:
        self._outbox = outbox
        self._client = client
        self._storage = storage

    async def __call__(self, command: ClaimedCommand) -> None:
        application_id = UUID(command.payload["application_id"])
        version = int(command.payload["forward_version"])
        body = await self._prepare(command, application_id, version)
        if body is None:
            return

        try:
            response = await self._client.submit(
                body,
                idempotency_key=idempotency_key(application_id, version),
                correlation_id=command.correlation_id,
            )
        except OutreachTransportError as exc:
            await self._retry_or_fail(command, application_id, f"transport:{exc}")
            return

        status = response.status_code
        if status in (401, 403):
            async with self._outbox.guarded(command) as session:
                await set_paused(
                    session, command.tenant_id, paused=True, reason=f"outreach_auth_{status}"
                )
                await queue_operator_notification(
                    session,
                    tenant_id=command.tenant_id,
                    category="forwarding_paused",
                    subject=f"outreach_auth_{status}:{datetime.now(UTC).date()}",
                    details={"status_code": status},
                    correlation_id=command.correlation_id,
                )
            raise DeferCommand("forwarding paused", PAUSED_RECHECK_SECONDS)
        if status == 429 or status >= 500:
            await self._retry_or_fail(command, application_id, f"http:{status}")
            return

        async with self._outbox.fenced(command) as session:
            application = await self._locked(session, application_id)
            if application is None or application.forward_version != version:
                return
            if status in (200, 201) and response.body and response.body.get("outreach_record_id"):
                await self._forwarded(session, command, application, response.body)
            else:
                await self._rejected(session, command, application, status, response.body)

    async def _prepare(
        self, command: ClaimedCommand, application_id: UUID, version: int
    ) -> bytes | None:
        """Step 1. Returns the bytes to send, or ``None`` when nothing should be sent, in which
        case the command is completed."""

        # The stored request is sealed under a key that has committed (protection/session.py).
        cipher = await committed_cipher(self._outbox.database, command.tenant_id)
        async with self._outbox.guarded(command) as session:
            body = await self._prepare_in(session, command, cipher, application_id, version)
        if body is None:
            async with self._outbox.fenced(command):
                pass
        return body

    async def _prepare_in(
        self,
        session: AsyncSession,
        command: ClaimedCommand,
        cipher: TenantCipher,
        application_id: UUID,
        version: int,
    ) -> bytes | None:
        application = await self._locked(session, application_id)
        if application is None or application.forward_version != version:
            return None
        job = await session.scalar(select(JobOpening).where(JobOpening.id == application.job_id))
        assert job is not None
        resuming = application.status == ApplicationStatus.FORWARDING.value
        auto = job.forwarding_mode == ForwardingMode.AUTO.value
        if not (
            resuming
            or application.status == ApplicationStatus.APPROVED.value
            or (application.status == ApplicationStatus.READY.value and auto)
        ):
            return None
        if await forwarding_paused(session):
            raise DeferCommand("forwarding paused", PAUSED_RECHECK_SECONDS)
        if (
            not resuming
            and auto
            and job.daily_forward_cap is not None
            and await self._sent_today(session, job.id, application.id) >= job.daily_forward_cap
        ):
            tomorrow = datetime.combine(datetime.now(UTC).date() + timedelta(days=1), time.min, UTC)
            raise DeferCommand(
                "daily forwarding cap reached",
                max((tomorrow - datetime.now(UTC)).total_seconds(), 60.0),
            )

        key = request_object_key(command.tenant_id, application_id, version)
        body: bytes | None = None
        if resuming:
            try:
                body = await read_object(self._storage, cipher, key)
            except (ObjectNotFoundError, DecryptionError):
                # Missing, or unreadable: rebuild. The idempotency key still de-duplicates.
                body = None
        if body is None:
            try:
                built = await build_request(session, self._storage, application)
            except RequestBuildError as exc:
                await self._mark(
                    session,
                    command,
                    application,
                    ApplicationStatus.FORWARD_REJECTED,
                    {"source": "local_validation", "errors": exc.to_json()},
                )
                return None
            body = json.dumps(built.payload, separators=(",", ":")).encode("utf-8")
            await put_sealed_object(self._storage, cipher, key, body)
        if not resuming:
            await session.execute(
                update(Application)
                .where(Application.id == application.id)
                .values(
                    status=ApplicationStatus.FORWARDING.value,
                    version=Application.version + 1,
                    updated_at=datetime.now(UTC),
                )
            )
        return body

    async def _retry_or_fail(
        self, command: ClaimedCommand, application_id: UUID, reason: str
    ) -> None:
        if command.attempts < self._outbox.policy.max_attempts:
            raise RetryableCommandError(reason)
        async with self._outbox.fenced(command) as session:
            application = await self._locked(session, application_id)
            if application is None:
                return
            await self._mark(
                session,
                command,
                application,
                ApplicationStatus.FORWARD_FAILED,
                {"source": "outreach_unavailable", "reason": reason, "attempts": command.attempts},
            )
            await queue_operator_notification(
                session,
                tenant_id=command.tenant_id,
                category="forward_failed",
                subject=f"{application_id}:v{application.forward_version}",
                details={"application_id": str(application_id), "reason": reason},
                correlation_id=command.correlation_id,
            )

    async def _forwarded(
        self,
        session: AsyncSession,
        command: ClaimedCommand,
        application: Application,
        body: dict[str, Any],
    ) -> None:
        now = datetime.now(UTC)
        await session.execute(
            update(Application)
            .where(Application.id == application.id)
            .values(
                status=ApplicationStatus.FORWARDED.value,
                outreach_record_id=UUID(str(body["outreach_record_id"])),
                outreach_intake_id=UUID(str(body["intake_id"])) if body.get("intake_id") else None,
                last_forward_error=None,
                forwarded_at=now,
                version=Application.version + 1,
                updated_at=now,
            )
        )
        await _audit(
            session,
            command.tenant_id,
            actor="system:worker",
            action="application.forwarded",
            application_id=application.id,
            outcome=AuditOutcome.SUCCEEDED,
            correlation_id=command.correlation_id,
            details={
                "outreach_record_id": str(body["outreach_record_id"]),
                "forward_version": application.forward_version,
            },
        )
        logger.info(
            "application_forwarded",
            extra={"correlation_id": str(command.correlation_id), "status": "forwarded"},
        )

    async def _rejected(
        self,
        session: AsyncSession,
        command: ClaimedCommand,
        application: Application,
        status: int,
        body: dict[str, Any] | None,
    ) -> None:
        error: dict[str, Any] = {
            "source": "outreach",
            "status_code": status,
            "code": (body or {}).get("code"),
            "errors": (body or {}).get("errors"),
        }
        await self._mark(session, command, application, ApplicationStatus.FORWARD_REJECTED, error)
        if status == 409:
            await queue_operator_notification(
                session,
                tenant_id=command.tenant_id,
                category="forward_idempotency_conflict",
                subject=f"{application.id}:v{application.forward_version}",
                details={"application_id": str(application.id)},
                correlation_id=command.correlation_id,
            )

    async def _mark(
        self,
        session: AsyncSession,
        command: ClaimedCommand,
        application: Application,
        status: ApplicationStatus,
        error: dict[str, Any],
    ) -> None:
        await session.execute(
            update(Application)
            .where(Application.id == application.id)
            .values(
                status=status.value,
                last_forward_error=error,
                version=Application.version + 1,
                updated_at=datetime.now(UTC),
            )
        )
        await _audit(
            session,
            command.tenant_id,
            actor="system:worker",
            action=f"application.{status.value}",
            application_id=application.id,
            outcome=AuditOutcome.REJECTED
            if status is ApplicationStatus.FORWARD_REJECTED
            else AuditOutcome.FAILED,
            correlation_id=command.correlation_id,
            details={"source": error.get("source"), "status_code": error.get("status_code")},
        )

    @staticmethod
    async def _locked(session: AsyncSession, application_id: UUID) -> Application | None:
        return await session.scalar(
            select(Application)
            .where(Application.id == application_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def _sent_today(session: AsyncSession, job_id: UUID, exclude: UUID) -> int:
        start = datetime.combine(datetime.now(UTC).date(), time.min, UTC)
        value = await session.scalar(
            select(func.count())
            .select_from(Application)
            .where(
                Application.job_id == job_id,
                Application.id != exclude,
                or_(
                    Application.status == ApplicationStatus.FORWARDING.value,
                    Application.forwarded_at >= start,
                ),
            )
        )
        return int(value or 0)
