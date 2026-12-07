"""The ``process_raw_record`` handler: raw partner payload to candidate and application.

Runs inside one fenced outbox transaction, so the record status, candidate changes, duplicate
flags, application and follow-up commands commit together with the command's completion.

A payload the adapter cannot map is quarantined: the record is marked with the reason, no
candidate is touched, and the command completes (retrying cannot fix the data).
"""

import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.applications.service import ApplicationService
from hiring_platform.domain.enums import RawRecordStatus, SourceProvider
from hiring_platform.ingestion.dedupe import ingest_candidate, lock_tenant_ingestion
from hiring_platform.ingestion.normalize import normalize
from hiring_platform.persistence.models import CandidateCV, RawSourceRecord, SourcingRun
from hiring_platform.protection.fields import ProtectedDataUnavailableError, raw_payload
from hiring_platform.protection.session import tenant_cipher
from hiring_platform.sourcing.contract import SourcedCandidateV1
from hiring_platform.sourcing.errors import MappingError
from hiring_platform.sourcing.ports import SourceProviderPort
from hiring_platform.workers.outbox import ClaimedCommand, CommandType, Outbox, enqueue

logger = logging.getLogger("hiring_platform.pipeline")


class ProcessRawRecordHandler:
    command_type = CommandType.PROCESS_RAW_RECORD

    def __init__(
        self,
        outbox: Outbox,
        sources: dict[SourceProvider, SourceProviderPort],
        applications: ApplicationService,
    ) -> None:
        self._outbox = outbox
        self._sources = sources
        self._applications = applications

    async def __call__(self, command: ClaimedCommand) -> None:
        record_id = UUID(command.payload["raw_record_id"])
        async with self._outbox.fenced(command) as session:
            record = await session.scalar(
                select(RawSourceRecord).where(RawSourceRecord.id == record_id).with_for_update()
            )
            if record is None or record.status != RawRecordStatus.RECEIVED.value:
                return
            await self.process(session, record)

    async def process(self, session: AsyncSession, record: RawSourceRecord) -> None:
        adapter = self._sources[SourceProvider(record.provider)]
        try:
            payload = raw_payload(await tenant_cipher(session), record)
        except ProtectedDataUnavailableError:
            await self._quarantine(session, record, "payload_purged")
            return
        try:
            candidate = normalize(adapter.to_sourced_candidate(payload))
        except MappingError as exc:
            await self._quarantine(session, record, exc.reason)
            return

        await lock_tenant_ingestion(session, record.tenant_id)
        result = await ingest_candidate(
            session, tenant_id=record.tenant_id, candidate=candidate, raw_record_id=record.id
        )
        await self._queue_cv_fetch(session, record, result.candidate_id, candidate)
        if record.job_id is not None:
            await self._applications.ensure(
                session,
                tenant_id=record.tenant_id,
                job_id=record.job_id,
                candidate_id=result.candidate_id,
                correlation_id=record.correlation_id,
            )
        if result.changed:
            await self._applications.candidate_changed(
                session, record.tenant_id, result.candidate_id
            )
        await session.execute(
            update(RawSourceRecord)
            .where(RawSourceRecord.id == record.id)
            .values(status=RawRecordStatus.PROCESSED.value, processed_at=datetime.now(UTC))
        )
        logger.info(
            "raw_record_processed",
            extra={
                "provider": record.provider,
                "correlation_id": str(record.correlation_id),
                "candidate_created": result.created,
                "duplicate_flags": len(result.duplicate_flags),
            },
        )

    async def _queue_cv_fetch(
        self,
        session: AsyncSession,
        record: RawSourceRecord,
        candidate_id: UUID,
        candidate: SourcedCandidateV1,
    ) -> None:
        resume = candidate.resume
        if resume is None:
            return
        already = await session.scalar(
            select(CandidateCV.id).where(
                CandidateCV.candidate_id == candidate_id,
                CandidateCV.provider == record.provider,
                CandidateCV.provider_resume_id == resume.provider_resume_id,
            )
        )
        if already is not None:
            return
        await enqueue(
            session,
            tenant_id=record.tenant_id,
            command_type=CommandType.FETCH_CV,
            payload={
                "candidate_id": str(candidate_id),
                "provider": record.provider,
                "resume": resume.model_dump(mode="json"),
            },
            idempotency_key=(
                f"fetch_cv:{candidate_id}:{record.provider}:{resume.provider_resume_id}"
            )[:255],
            correlation_id=record.correlation_id,
        )

    @staticmethod
    async def _quarantine(session: AsyncSession, record: RawSourceRecord, reason: str) -> None:
        await session.execute(
            update(RawSourceRecord)
            .where(RawSourceRecord.id == record.id)
            .values(
                status=RawRecordStatus.QUARANTINED.value,
                quarantine_reason=reason[:500],
                processed_at=datetime.now(UTC),
            )
        )
        if record.sourcing_run_id is not None:
            await session.execute(
                update(SourcingRun)
                .where(SourcingRun.id == record.sourcing_run_id)
                .values(quarantined=SourcingRun.quarantined + 1)
            )
        logger.warning(
            "raw_record_quarantined",
            extra={
                "provider": record.provider,
                "reason_code": reason[:200],
                "correlation_id": str(record.correlation_id),
            },
        )
