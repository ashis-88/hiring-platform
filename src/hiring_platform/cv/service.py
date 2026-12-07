"""The ``fetch_cv`` handler: download a resume, check it, store it, make it current.

The download happens outside any transaction; storing the result and completing the command
happen in one fenced transaction afterwards. Provider failures are classified:

- not found: recorded as a rejected CV (``not_found``), command completes;
- unavailable after the adapter's own retries: the command is retried later;
- authentication: the provider is disabled for the tenant and an operator is notified.

Accepted files are sealed under the tenant's data key before they reach object storage (V2
task 12); the row records the key version, and the object lives at the content-addressed key with
a ``.sealed`` suffix.
"""

import hashlib
import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.applications.service import ApplicationService
from hiring_platform.connectors.scope import tenant_scope
from hiring_platform.cv.sniff import CVRejection, check_cv
from hiring_platform.cv.storage import ObjectStoragePort, cv_object_key
from hiring_platform.domain.enums import CVStatus, SourceProvider
from hiring_platform.persistence.models import Candidate, CandidateCV
from hiring_platform.protection.objects import put_sealed_cv
from hiring_platform.protection.session import committed_cipher
from hiring_platform.sourcing.contract import ResumeRef
from hiring_platform.sourcing.errors import (
    ProviderAuthError,
    ProviderNotFoundError,
    ProviderRequestError,
    ProviderUnavailableError,
)
from hiring_platform.sourcing.ports import SourceProviderPort
from hiring_platform.sourcing.providers_state import disable_provider
from hiring_platform.workers.errors import RetryableCommandError
from hiring_platform.workers.outbox import ClaimedCommand, CommandType, Outbox

logger = logging.getLogger("hiring_platform.cv")


class FetchCVHandler:
    command_type = CommandType.FETCH_CV

    def __init__(
        self,
        outbox: Outbox,
        sources: dict[SourceProvider, SourceProviderPort],
        storage: ObjectStoragePort,
        applications: ApplicationService,
    ) -> None:
        self._outbox = outbox
        self._sources = sources
        self._storage = storage
        self._applications = applications

    async def __call__(self, command: ClaimedCommand) -> None:
        payload = command.payload
        candidate_id = UUID(payload["candidate_id"])
        provider = SourceProvider(payload["provider"])
        resume = ResumeRef.model_validate(payload["resume"])
        filename = (resume.filename or f"resume-{resume.provider_resume_id}")[:255]

        content: bytes | None = None
        declared: str | None = resume.declared_media_type
        rejection: CVRejection | None = None
        try:
            with tenant_scope(command.tenant_id):
                downloaded = await self._sources[provider].download_resume(resume)
            content = downloaded.content
            declared = downloaded.content_type or declared
        except ProviderNotFoundError:
            rejection = CVRejection.NOT_FOUND
        except ProviderUnavailableError as exc:
            raise RetryableCommandError(f"resume download: {exc}") from exc
        except ProviderRequestError:
            rejection = CVRejection.NOT_FOUND
        except ProviderAuthError:
            async with self._outbox.fenced(command) as session:
                await disable_provider(
                    session,
                    tenant_id=command.tenant_id,
                    provider=provider,
                    reason="auth_failed",
                    correlation_id=command.correlation_id,
                )
            return

        media_type: str | None = None
        sha256: str | None = None
        key: str | None = None
        key_version: int | None = None
        if content is not None:
            check = check_cv(content, declared)
            rejection, media_type = check.rejection, check.media_type
            if rejection is None and media_type is not None:
                sha256 = hashlib.sha256(content).hexdigest()
                cipher = await committed_cipher(self._outbox.database, command.tenant_id)
                key = await put_sealed_cv(
                    self._storage,
                    cipher,
                    cv_object_key(command.tenant_id, candidate_id, sha256),
                    content,
                )
                key_version = cipher.version

        async with self._outbox.fenced(command) as session:
            await self.record(
                session,
                tenant_id=command.tenant_id,
                candidate_id=candidate_id,
                provider=provider,
                resume=resume,
                filename=filename,
                media_type=media_type,
                size=len(content) if content is not None and rejection is None else None,
                sha256=sha256,
                key=key,
                key_version=key_version,
                rejection=rejection,
            )

    async def record(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        candidate_id: UUID,
        provider: SourceProvider,
        resume: ResumeRef,
        filename: str,
        media_type: str | None,
        size: int | None,
        sha256: str | None,
        key: str | None,
        rejection: CVRejection | None,
        key_version: int | None = None,
    ) -> None:
        exists = await session.scalar(
            select(Candidate.id).where(Candidate.id == candidate_id).with_for_update()
        )
        if exists is None:
            return
        accepted = rejection is None
        reason = rejection.value if rejection is not None else None
        if accepted:
            await session.execute(
                update(CandidateCV)
                .where(CandidateCV.candidate_id == candidate_id, CandidateCV.is_current)
                .values(is_current=False)
            )
        await session.execute(
            insert(CandidateCV).values(
                id=uuid4(),
                tenant_id=tenant_id,
                candidate_id=candidate_id,
                provider=provider.value,
                provider_resume_id=resume.provider_resume_id,
                object_key=key,
                filename=filename,
                media_type=media_type,
                size_bytes=size,
                sha256=sha256,
                status=(CVStatus.ACCEPTED if accepted else CVStatus.REJECTED).value,
                rejection_reason=reason,
                is_current=accepted,
                fetched_at=datetime.now(UTC),
                key_version=key_version if key is not None else None,
            )
        )
        logger.info(
            "cv_recorded",
            extra={
                "provider": provider.value,
                "status": "accepted" if accepted else "rejected",
                "reason_code": reason,
            },
        )
        if accepted:
            await self._applications.candidate_changed(session, tenant_id, candidate_id)
