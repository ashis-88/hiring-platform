"""Job post sync: publish, update and close a job on a partner board (P5-REQ-016 criteria 1-2).

A recruiter triggers each action; nothing posts automatically. The outcome is stored in
``connector_job_posts``. A successful publish also records the board's job reference (and our
``external_id``) in ``job_provider_refs``, so applicant webhooks that carry either reference are
attached to the job. A failure is recorded with its error class and returned to the caller; a
``retryable`` or ``quota`` failure is safe to repeat because boards key the posting on our
``external_id``.
"""

import hashlib
from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.connectors.ports import (
    JobPostAction,
    JobPosting,
    JobPostResult,
    JobPostSyncPort,
)
from hiring_platform.connectors.scope import tenant_scope
from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import JobStatus, SourceProvider
from hiring_platform.errors import DomainError, not_found
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import ConnectorJobPost, JobOpening, JobProviderRef
from hiring_platform.sourcing.errors import ErrorClass, ProviderError
from hiring_platform.sourcing.ports import SourceProviderPort


class JobPostOut(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str
    job_id: UUID
    external_id: str
    provider_job_ref: str | None
    state: str
    last_action: str
    provider_status: str | None
    last_error_class: str | None
    last_error_code: str | None
    synced_at: datetime | None
    updated_at: datetime


class JobPostListOut(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    items: tuple[JobPostOut, ...]


def external_id_for(job_id: UUID) -> str:
    return f"hp-{job_id}"


def _out(row: ConnectorJobPost) -> JobPostOut:
    return JobPostOut(
        provider=row.provider,
        job_id=row.job_id,
        external_id=row.external_id,
        provider_job_ref=row.provider_job_ref,
        state=row.state,
        last_action=row.last_action,
        provider_status=row.provider_status,
        last_error_class=row.last_error_class,
        last_error_code=row.last_error_code,
        synced_at=row.synced_at,
        updated_at=row.updated_at,
    )


def _content_digest(posting: JobPosting) -> str:
    material = "\x1f".join(
        (posting.title, posting.description, posting.company_name, posting.location,
         posting.seniority or "")
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _failure(provider: SourceProvider, exc: ProviderError) -> DomainError:
    retryable = exc.error_class in (ErrorClass.RETRYABLE, ErrorClass.QUOTA)
    return DomainError(
        code=f"job_post_{exc.error_class.value}",
        message=f"{provider.value} did not accept the job post ({exc.code}).",
        status_code=503 if retryable else 502,
        retryable=retryable,
    )


class JobPostSyncService:
    def __init__(self, database: Database, sources: dict[SourceProvider, SourceProviderPort]):
        self._db = database
        self._sources = sources

    def _adapter(self, provider: SourceProvider, action: JobPostAction) -> JobPostSyncPort:
        adapter = self._sources.get(provider)
        supports = getattr(adapter, "supports_job_action", None)
        if (
            adapter is None
            or not isinstance(adapter, JobPostSyncPort)
            or (callable(supports) and not supports(action))
        ):
            raise DomainError(
                code="job_post_not_supported",
                message=f"The {provider.value} connector does not support job {action.value}.",
                status_code=409,
            )
        return adapter

    async def list(self, actor: Actor, job_id: UUID) -> JobPostListOut:
        async with self._db.tenant_transaction(actor.tenant_id) as session:
            rows = (
                await session.scalars(
                    select(ConnectorJobPost)
                    .where(ConnectorJobPost.job_id == job_id)
                    .order_by(ConnectorJobPost.provider)
                )
            ).all()
        return JobPostListOut(items=tuple(_out(row) for row in rows))

    async def sync(
        self, actor: Actor, job_id: UUID, provider: SourceProvider, action: JobPostAction
    ) -> JobPostOut:
        adapter = self._adapter(provider, action)
        async with self._db.tenant_transaction(actor.tenant_id) as session:
            job = await session.scalar(select(JobOpening).where(JobOpening.id == job_id))
            if job is None:
                raise not_found("job")
            existing = await session.scalar(
                select(ConnectorJobPost).where(
                    ConnectorJobPost.job_id == job_id, ConnectorJobPost.provider == provider.value
                )
            )
        if action is not JobPostAction.CLOSE and job.status != JobStatus.OPEN.value:
            raise DomainError(
                code="job_not_open", message="Only an open job can be posted.", status_code=409
            )
        if action is not JobPostAction.PUBLISH and (
            existing is None or existing.state not in ("published", "failed")
        ):
            raise DomainError(
                code="job_post_missing",
                message=f"The job has no {provider.value} posting to {action.value}.",
                status_code=409,
            )
        posting = JobPosting(
            job_id=job_id,
            external_id=external_id_for(job_id),
            title=job.title,
            description=job.jd_full_text,
            company_name=job.company_name,
            location=job.company_location,
            seniority=job.seniority,
            provider_job_ref=existing.provider_job_ref if existing else None,
        )
        try:
            with tenant_scope(actor.tenant_id):
                if action is JobPostAction.PUBLISH:
                    result = await adapter.publish_job(posting)
                elif action is JobPostAction.UPDATE:
                    result = await adapter.update_job(posting)
                else:
                    result = await adapter.close_job(posting)
        except ProviderError as exc:
            await self._record(actor, provider, posting, action, None, exc)
            raise _failure(provider, exc) from None
        return await self._record(actor, provider, posting, action, result, None)

    async def _record(
        self,
        actor: Actor,
        provider: SourceProvider,
        posting: JobPosting,
        action: JobPostAction,
        result: JobPostResult | None,
        error: ProviderError | None,
    ) -> JobPostOut:
        now = datetime.now(UTC)
        if error is not None:
            state = "failed"
        elif action is JobPostAction.CLOSE:
            state = "closed"
        else:
            state = "published"
        values = {
            "external_id": posting.external_id,
            "provider_job_ref": (result.provider_job_ref if result else None)
            or posting.provider_job_ref,
            "state": state,
            "last_action": action.value,
            "provider_status": result.provider_status if result else None,
            "content_sha256": _content_digest(posting),
            "last_error_class": error.error_class.value if error else None,
            "last_error_code": error.code[:64] if error else None,
            "synced_at": now if error is None else None,
            "updated_at": now,
        }
        async with self._db.tenant_transaction(actor.tenant_id) as session:
            statement = pg_insert(ConnectorJobPost).values(
                tenant_id=actor.tenant_id, provider=provider.value, job_id=posting.job_id, **values
            )
            update_values = dict(values)
            if error is not None:
                update_values.pop("synced_at")  # keep the time of the last successful sync
            row = await session.scalar(
                statement.on_conflict_do_update(
                    index_elements=["tenant_id", "provider", "job_id"], set_=update_values
                ).returning(ConnectorJobPost)
            )
            assert row is not None
            if error is None and action is JobPostAction.PUBLISH:
                refs = {posting.external_id, row.provider_job_ref}
                for ref in refs:
                    if ref:
                        await session.execute(
                            pg_insert(JobProviderRef)
                            .values(
                                tenant_id=actor.tenant_id,
                                provider=provider.value,
                                external_job_ref=ref[:255],
                                job_id=posting.job_id,
                            )
                            .on_conflict_do_nothing()
                        )
            await AuditRecorder(session, actor.tenant_id).record(
                AuditEntry(
                    actor=actor.label,
                    action=f"job_post.{action.value}",
                    subject_type="job_opening",
                    subject_id=str(posting.job_id),
                    outcome=AuditOutcome.SUCCEEDED if error is None else AuditOutcome.FAILED,
                    correlation_id=actor.correlation_id,
                    details={
                        "provider": provider.value,
                        "provider_status": values["provider_status"],
                        "error_class": values["last_error_class"],
                        "error_code": values["last_error_code"],
                    },
                )
            )
            return _out(row)
