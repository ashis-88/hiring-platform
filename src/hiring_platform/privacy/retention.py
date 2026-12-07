"""Retention profiles, tenant policies and the retention sweep.

Profiles (``retention_profiles``, seeded by migration 0005) carry the defaults for the data classes
held here, with the AI HRMS profile codes. A tenant sets its own period per profile, with a reason
(P5-REQ-007 criterion 6: retention is tenant policy, not a hard-coded constant). The sweep then
purges, per tenant, every value whose retention trigger is older than the effective period:

==================== ======================= ==========================================
Profile              Trigger                 Purged at expiry
==================== ======================= ==========================================
sourcing_raw_record  record received         raw partner payload (processed/quarantined)
candidate_contact    applications closed     contacts, stored Outreach requests
candidate_cv         applications closed     CV objects and CV metadata
interview_transcript interview ended         interview report (includes the transcript)
interview_schedule   interview ended         Outreach handoff document
==================== ======================= ==========================================

"Applications closed" means the candidate has no application for a job that is not closed and no
interview that has not ended. The trigger time is the latest of the candidate's last change, its
applications' last change, its jobs' closing and its interviews' end, so new activity restarts
the period. Purging is not activity: it does not move any of these times.

Legal holds win over every period: a tenant hold stops the sweep for the tenant, and a candidate
hold protects that candidate's merge lineage. Each purge batch is audited (``retention.purged``)
in the transaction that performs it.
"""

import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.cv.storage import ObjectStoragePort
from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import TERMINAL_INTERVIEW_STATES, RawRecordStatus
from hiring_platform.errors import FieldError, invalid, not_found
from hiring_platform.ingestion.dedupe import lock_tenant_ingestion
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import RetentionProfile, TenantRetentionPolicy
from hiring_platform.privacy.holds import HoldState, hold_state
from hiring_platform.privacy.purge import (
    PurgeCounts,
    delete_contacts,
    delete_request_objects,
    purge_cvs,
    purge_handoffs,
    purge_raw_payloads,
    purge_reports,
)

logger = logging.getLogger("hiring_platform.privacy.retention")

RETENTION_ACTOR = "system:retention"
MIN_DAYS = 1
MAX_DAYS = 36500
# Batches per profile per tenant per run: bounds one run's work; the next run continues.
MAX_BATCHES = 20


class ProfileCode(StrEnum):
    SOURCING_RAW_RECORD = "sourcing_raw_record"
    CANDIDATE_CONTACT = "candidate_contact"
    CANDIDATE_CV = "candidate_cv"
    INTERVIEW_TRANSCRIPT = "interview_transcript"
    INTERVIEW_SCHEDULE = "interview_schedule"


@dataclass(frozen=True, slots=True)
class EffectiveRetention:
    code: str
    data_class: str
    trigger_event: str
    retention_days: int
    default_days: int
    expiry_action: str
    on_erasure: str
    legal_reference: str
    approval_status: str
    stores: tuple[str, ...]
    overridden: bool
    override_reason: str | None
    set_by: str | None
    updated_at: datetime | None


async def effective_policies(session: AsyncSession) -> dict[str, EffectiveRetention]:
    """Every profile with the bound tenant's policy applied."""

    rows = (
        await session.execute(
            select(RetentionProfile, TenantRetentionPolicy)
            .outerjoin(
                TenantRetentionPolicy,
                TenantRetentionPolicy.profile_code == RetentionProfile.code,
            )
            .order_by(RetentionProfile.code)
        )
    ).all()
    result: dict[str, EffectiveRetention] = {}
    for profile, policy in rows:
        result[profile.code] = EffectiveRetention(
            code=profile.code,
            data_class=profile.data_class,
            trigger_event=profile.trigger_event,
            retention_days=policy.retention_days if policy is not None else profile.default_days,
            default_days=profile.default_days,
            expiry_action=profile.expiry_action,
            on_erasure=profile.on_erasure,
            legal_reference=profile.legal_reference,
            approval_status="tenant_policy" if policy is not None else profile.approval_status,
            stores=tuple(profile.stores),
            overridden=policy is not None,
            override_reason=policy.reason if policy is not None else None,
            set_by=policy.set_by if policy is not None else None,
            updated_at=policy.updated_at if policy is not None else None,
        )
    return result


async def set_policy(
    session: AsyncSession, actor: Actor, code: str, *, retention_days: int, reason: str
) -> EffectiveRetention:
    policies = await effective_policies(session)
    current = policies.get(code)
    if current is None:
        raise not_found("retention profile")
    errors: list[FieldError] = []
    if not MIN_DAYS <= retention_days <= MAX_DAYS:
        errors.append(
            FieldError(("body", "retention_days"), "out_of_range",
                       f"Use {MIN_DAYS} to {MAX_DAYS} days.")
        )  # fmt: skip
    if not 1 <= len(reason.strip()) <= 1000:
        errors.append(
            FieldError(("body", "reason"), "invalid_reason",
                       "Give a reason of 1 to 1000 characters.")
        )  # fmt: skip
    if errors:
        raise invalid(errors)
    now = datetime.now(UTC)
    statement = pg_insert(TenantRetentionPolicy).values(
        tenant_id=actor.tenant_id,
        profile_code=code,
        retention_days=retention_days,
        reason=reason.strip(),
        set_by=actor.label,
        updated_at=now,
    )
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=["tenant_id", "profile_code"],
            set_={
                "retention_days": statement.excluded.retention_days,
                "reason": statement.excluded.reason,
                "set_by": statement.excluded.set_by,
                "updated_at": statement.excluded.updated_at,
            },
        )
    )
    await AuditRecorder(session, actor.tenant_id).record(
        AuditEntry(
            actor=actor.label,
            action="retention.policy_set",
            subject_type="retention_profile",
            subject_id=code,
            outcome=AuditOutcome.SUCCEEDED,
            correlation_id=actor.correlation_id,
            details={
                "previous_days": current.retention_days,
                "retention_days": retention_days,
                "default_days": current.default_days,
                "reason": reason.strip(),
            },
        )
    )
    return (await effective_policies(session))[code]


# ----- the sweep -----

_TERMINAL = sorted(state.value for state in TERMINAL_INTERVIEW_STATES)

# Candidates whose applications are all closed since before :cutoff, not held, that still have
# something of the given class. ``{has}`` is one of the EXISTS clauses below.
_CLOSED_CANDIDATES = """
SELECT c.id FROM candidates c
 WHERE c.id <> ALL (CAST(:held AS uuid[]))
   AND NOT EXISTS (
        SELECT 1 FROM applications a JOIN job_openings j ON j.id = a.job_id
         WHERE a.candidate_id = c.id AND j.status <> 'closed')
   AND NOT EXISTS (
        SELECT 1 FROM interviews i
         WHERE i.candidate_id = c.id AND i.state <> ALL (CAST(:terminal AS text[])))
   AND GREATEST(
        c.updated_at,
        (SELECT max(GREATEST(a.updated_at, j.closed_at))
           FROM applications a JOIN job_openings j ON j.id = a.job_id
          WHERE a.candidate_id = c.id),
        (SELECT max(COALESCE(i.completed_at, i.failed_at, i.cancelled_at, i.updated_at))
           FROM interviews i WHERE i.candidate_id = c.id)
       ) < :cutoff
   AND {has}
 ORDER BY c.id
 LIMIT :limit
 FOR UPDATE OF c SKIP LOCKED
"""
_HAS_CONTACTS = "EXISTS (SELECT 1 FROM candidate_contacts k WHERE k.candidate_id = c.id)"
_HAS_CVS = (
    "EXISTS (SELECT 1 FROM candidate_cvs v WHERE v.candidate_id = c.id AND v.purged_at IS NULL)"
)

_RAW_RECORDS = text(
    """
SELECT r.id FROM raw_source_records r
 WHERE r.payload_purged_at IS NULL
   AND r.status <> :received
   AND r.received_at < :cutoff
   AND NOT EXISTS (
        SELECT 1 FROM candidate_source_profiles p
         WHERE p.candidate_id = ANY (CAST(:held AS uuid[]))
           AND (p.last_raw_record_id = r.id
                OR (p.provider = r.provider AND p.source_profile_id = r.source_profile_id)))
 ORDER BY r.received_at
 LIMIT :limit
 FOR UPDATE OF r SKIP LOCKED
"""
)

# ``{column}`` is ``report`` or ``handoff``.
_ENDED_INTERVIEWS = """
SELECT i.id FROM interviews i
 WHERE i.state = ANY (CAST(:terminal AS text[]))
   AND i.{column}_purged_at IS NULL
   AND (i.{column} IS NOT NULL OR i.{column}_ciphertext IS NOT NULL)
   AND COALESCE(i.completed_at, i.failed_at, i.cancelled_at, i.updated_at) < :cutoff
   AND i.candidate_id <> ALL (CAST(:held AS uuid[]))
 ORDER BY i.id
 LIMIT :limit
 FOR UPDATE OF i SKIP LOCKED
"""
_ENDED_REPORTS = text(_ENDED_INTERVIEWS.format(column="report"))
_ENDED_HANDOFFS = text(_ENDED_INTERVIEWS.format(column="handoff"))
_CLOSED_WITH_CONTACTS = text(_CLOSED_CANDIDATES.format(has=_HAS_CONTACTS))
_CLOSED_WITH_CVS = text(_CLOSED_CANDIDATES.format(has=_HAS_CVS))


type Step = Callable[[AsyncSession, UUID, datetime, HoldState], Awaitable[PurgeCounts]]


@dataclass
class RetentionSweeper:
    """Runs the retention sweep for every tenant at most once per ``interval``."""

    database: Database
    storage: ObjectStoragePort
    tenants: Callable[[], Awaitable[list[UUID]]]
    batch_size: int = 200
    interval: timedelta = timedelta(hours=1)
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    _last_run: dict[UUID, datetime] = field(default_factory=dict, init=False, repr=False)

    async def run_due(self, only_tenants: Iterable[UUID] | None = None) -> PurgeCounts:
        allowed = frozenset(only_tenants) if only_tenants is not None else None
        totals = PurgeCounts()
        now = self.clock()
        for tenant_id in await self.tenants():
            if allowed is not None and tenant_id not in allowed:
                continue
            last = self._last_run.get(tenant_id)
            if last is not None and now - last < self.interval:
                continue
            try:
                totals.add(await self.sweep(tenant_id))
            except Exception as exc:  # noqa: BLE001 - one tenant must not stop the others
                logger.error(
                    "retention_sweep_failed",
                    extra={"tenant_id": str(tenant_id), "exception_type": type(exc).__name__},
                )
                continue
            self._last_run[tenant_id] = now
        return totals

    async def sweep(self, tenant_id: UUID) -> PurgeCounts:
        """Purge everything past its period for one tenant. Safe to run concurrently."""

        totals = PurgeCounts()
        steps: list[tuple[ProfileCode, Step]] = [
            (ProfileCode.SOURCING_RAW_RECORD, self._raw_records),
            (ProfileCode.INTERVIEW_TRANSCRIPT, self._reports),
            (ProfileCode.INTERVIEW_SCHEDULE, self._handoffs),
            (ProfileCode.CANDIDATE_CONTACT, self._contacts),
            (ProfileCode.CANDIDATE_CV, self._cvs),
        ]
        for code, step in steps:
            for _ in range(MAX_BATCHES):
                counts = await self._batch(tenant_id, code, step)
                if counts is None:
                    return totals  # tenant-wide hold
                totals.add(counts)
                if counts.total < self.batch_size:
                    break
        return totals

    async def _batch(self, tenant_id: UUID, code: ProfileCode, step: Step) -> PurgeCounts | None:
        async with self.database.tenant_transaction(tenant_id) as session:
            holds = await hold_state(session)
            if holds.tenant_held:
                return None
            policy = (await effective_policies(session))[code.value]
            now = self.clock()
            cutoff = now - timedelta(days=policy.retention_days)
            counts = await step(session, tenant_id, cutoff, holds)
            if counts.total:
                await AuditRecorder(session, tenant_id).record(
                    AuditEntry(
                        actor=RETENTION_ACTOR,
                        action="retention.purged",
                        subject_type="retention_profile",
                        subject_id=code.value,
                        outcome=AuditOutcome.SUCCEEDED,
                        correlation_id=uuid4(),
                        details={
                            "retention_days": policy.retention_days,
                            "policy": policy.approval_status,
                            "cutoff": cutoff.isoformat(),
                            "counts": counts.as_dict(),
                        },
                    )
                )
                logger.info(
                    "retention_purged",
                    extra={"tenant_id": str(tenant_id), "profile": code.value, **counts.as_dict()},
                )
            return counts

    def _params(self, cutoff: datetime, holds: HoldState) -> dict[str, object]:
        return {
            "cutoff": cutoff,
            "held": sorted(holds.candidates),
            "terminal": _TERMINAL,
            "limit": self.batch_size,
        }

    async def _raw_records(
        self, session: AsyncSession, tenant_id: UUID, cutoff: datetime, holds: HoldState
    ) -> PurgeCounts:
        ids = (
            await session.scalars(
                _RAW_RECORDS,
                {**self._params(cutoff, holds), "received": RawRecordStatus.RECEIVED.value},
            )
        ).all()
        return PurgeCounts(source_records=await purge_raw_payloads(session, ids, self.clock()))

    async def _reports(
        self, session: AsyncSession, tenant_id: UUID, cutoff: datetime, holds: HoldState
    ) -> PurgeCounts:
        ids = (await session.scalars(_ENDED_REPORTS, self._params(cutoff, holds))).all()
        return PurgeCounts(reports=await purge_reports(session, ids, self.clock()))

    async def _handoffs(
        self, session: AsyncSession, tenant_id: UUID, cutoff: datetime, holds: HoldState
    ) -> PurgeCounts:
        ids = (await session.scalars(_ENDED_HANDOFFS, self._params(cutoff, holds))).all()
        return PurgeCounts(handoffs=await purge_handoffs(session, ids, self.clock()))

    async def _contacts(
        self, session: AsyncSession, tenant_id: UUID, cutoff: datetime, holds: HoldState
    ) -> PurgeCounts:
        # Ingestion inserts contacts under this lock; taking it keeps a concurrent ingestion from
        # attaching a contact to a candidate being purged.
        await lock_tenant_ingestion(session, tenant_id)
        ids = (await session.scalars(_CLOSED_WITH_CONTACTS, self._params(cutoff, holds))).all()
        if not ids:
            return PurgeCounts()
        requests = await delete_request_objects(session, self.storage, tenant_id, ids)
        return PurgeCounts(
            contacts=await delete_contacts(session, ids), request_objects=requests
        )

    async def _cvs(
        self, session: AsyncSession, tenant_id: UUID, cutoff: datetime, holds: HoldState
    ) -> PurgeCounts:
        ids = (await session.scalars(_CLOSED_WITH_CVS, self._params(cutoff, holds))).all()
        rows, objects = await purge_cvs(session, self.storage, ids, self.clock())
        return PurgeCounts(documents=rows, document_objects=objects)
