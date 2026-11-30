from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import JobOpening
from tests.integration.conftest import TenantFactory

pytestmark = pytest.mark.integration


async def insert_job(database: Database, tenant_id: UUID, *, as_tenant: UUID | None = None) -> UUID:
    job_id = uuid4()
    async with database.tenant_transaction(as_tenant or tenant_id) as session:
        await session.execute(
            text(
                "INSERT INTO job_openings (id, tenant_id, title, jd_full_text, role_title, "
                "company_name, company_location) VALUES (:id, :tenant, 'Backend Engineer', "
                "'Build services.', 'Backend Engineer', 'Acme', 'Bengaluru')"
            ),
            {"id": job_id, "tenant": tenant_id},
        )
    return job_id


async def count_jobs(database: Database, tenant_id: UUID) -> int:
    async with database.tenant_transaction(tenant_id) as session:
        return int(await session.scalar(select(func.count()).select_from(JobOpening)) or 0)


async def test_tenant_sees_only_its_rows(app_db: Database, make_tenant: TenantFactory) -> None:
    tenant_a, tenant_b = await make_tenant(), await make_tenant()
    await insert_job(app_db, tenant_a)
    await insert_job(app_db, tenant_a)
    await insert_job(app_db, tenant_b)
    assert await count_jobs(app_db, tenant_a) == 2
    assert await count_jobs(app_db, tenant_b) == 1


async def test_cannot_write_rows_for_another_tenant(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant_a, tenant_b = await make_tenant(), await make_tenant()
    with pytest.raises(DBAPIError, match="row-level security"):
        await insert_job(app_db, tenant_b, as_tenant=tenant_a)


async def test_no_tenant_bound_sees_nothing(app_db: Database, make_tenant: TenantFactory) -> None:
    tenant = await make_tenant()
    await insert_job(app_db, tenant)
    async with app_db.session() as session:
        assert await session.scalar(select(func.count()).select_from(JobOpening)) == 0


async def test_cannot_update_another_tenants_rows(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant_a, tenant_b = await make_tenant(), await make_tenant()
    job = await insert_job(app_db, tenant_a)
    async with app_db.tenant_transaction(tenant_b) as session:
        result = await session.execute(
            text("UPDATE job_openings SET title = 'hijacked' WHERE id = :id"), {"id": job}
        )
    assert result.rowcount == 0  # type: ignore[attr-defined]
