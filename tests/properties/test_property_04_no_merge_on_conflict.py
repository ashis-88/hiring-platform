"""Property 4: de-duplication never merges on conflicting keys (Requirement 6.3).

For any sequence of profiles drawing emails and phones from small shared pools, whenever an
unseen profile's contacts already belong to two or more different candidates, it becomes a new
candidate and is flagged against each of them; and no contact ever belongs to two candidates.
Contacts are stored encrypted and found by blind index (V2 task 12), and no plaintext is stored.
"""

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, or_, select

from hiring_platform.domain.enums import SourceProvider
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import CandidateContact, CandidateDuplicateFlag
from hiring_platform.protection.session import tenant_cipher
from hiring_platform.sourcing.contract import SourcedCandidateV1
from tests.properties.db import ingest, new_tenant, raw_record

pytestmark = pytest.mark.integration

EMAILS = [f"p{i}@example.in" for i in range(4)]
PHONES = [f"+9198450{i:05d}" for i in range(4)]

profiles = st.lists(
    st.tuples(
        st.sets(st.sampled_from(EMAILS), max_size=2),
        st.sets(st.sampled_from(PHONES), max_size=2),
    ),
    min_size=1,
    max_size=6,
)


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(profiles=profiles)
async def test_conflicts_create_new_flagged_candidates(
    admin_db: Database, app_db: Database, profiles: list[tuple[set[str], set[str]]]
) -> None:
    tenant = await new_tenant(admin_db)
    record = await raw_record(app_db, tenant, SourceProvider.NAUKRI)
    for index, (emails, phones) in enumerate(profiles):
        contacts = [("email", e) for e in sorted(emails)] + [("phone", p) for p in sorted(phones)]
        async with app_db.tenant_transaction(tenant) as session:
            cipher = await tenant_cipher(session)
            owners = set()
            for kind, value in contacts:
                owner = await session.scalar(
                    select(CandidateContact.candidate_id).where(
                        CandidateContact.kind == kind,
                        CandidateContact.value_blind_index == cipher.contact_index(kind, value),
                    )
                )
                if owner is not None:
                    owners.add(owner)
        result = await ingest(
            app_db,
            tenant,
            SourcedCandidateV1(
                provider=SourceProvider.NAUKRI,
                source_profile_id=f"NK-{index}",
                full_name=f"Person {index}",
                emails=tuple(sorted(emails)),
                phones=tuple(sorted(phones)),
            ),
            record,
        )
        if len(owners) >= 2:
            assert result.created
            async with app_db.tenant_transaction(tenant) as session:
                for owner in owners:
                    flagged = await session.scalar(
                        select(func.count())
                        .select_from(CandidateDuplicateFlag)
                        .where(
                            or_(
                                (CandidateDuplicateFlag.candidate_a == owner)
                                & (CandidateDuplicateFlag.candidate_b == result.candidate_id),
                                (CandidateDuplicateFlag.candidate_b == owner)
                                & (CandidateDuplicateFlag.candidate_a == result.candidate_id),
                            )
                        )
                    )
                    assert flagged == 1
        elif len(owners) == 1:
            assert result.candidate_id in owners

    async with app_db.tenant_transaction(tenant) as session:
        rows = (
            await session.execute(
                select(
                    CandidateContact.kind, CandidateContact.value_blind_index, func.count()
                ).group_by(CandidateContact.kind, CandidateContact.value_blind_index)
            )
        ).all()
        plaintext = await session.scalar(
            select(func.count())
            .select_from(CandidateContact)
            .where(CandidateContact.value_normalized.is_not(None))
        )
    assert all(n == 1 for _, _, n in rows)
    assert plaintext == 0
