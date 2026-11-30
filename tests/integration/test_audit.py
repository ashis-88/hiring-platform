from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.persistence.database import Database
from tests.integration.conftest import TenantFactory

pytestmark = pytest.mark.integration


def entry(subject_id: str, action: str = "job.opened", **details: object) -> AuditEntry:
    return AuditEntry(
        actor="api_key:test",
        action=action,
        subject_type="job_opening",
        subject_id=subject_id,
        outcome=AuditOutcome.SUCCEEDED,
        correlation_id=uuid4(),
        details=dict(details),
    )


async def test_records_in_order_and_redacts(app_db: Database, make_tenant: TenantFactory) -> None:
    tenant = await make_tenant()
    subject = str(uuid4())
    async with app_db.tenant_transaction(tenant) as session:
        recorder = AuditRecorder(session, tenant)
        await recorder.record(entry(subject, "job.created", email="a@b.co", status="draft"))
        await recorder.record(entry(subject, "job.opened"))
    async with app_db.tenant_transaction(tenant) as session:
        history = await AuditRecorder(session, tenant).history("job_opening", subject)
    assert [event.action for event in history] == ["job.created", "job.opened"]
    assert history[0].details == {"email": "[REDACTED]", "status": "draft"}


@pytest.mark.parametrize(
    "statement",
    ["UPDATE audit_events SET action = 'tampered'", "DELETE FROM audit_events"],
)
async def test_runtime_role_cannot_change_audit(
    app_db: Database, make_tenant: TenantFactory, statement: str
) -> None:
    tenant = await make_tenant()
    async with app_db.tenant_transaction(tenant) as session:
        await AuditRecorder(session, tenant).record(entry(str(uuid4())))
    with pytest.raises(DBAPIError, match="permission denied"):
        async with app_db.tenant_transaction(tenant) as session:
            await session.execute(text(statement))


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_events SET action = 'tampered'",
        "DELETE FROM audit_events",
        "TRUNCATE audit_events",
    ],
)
async def test_even_the_owner_cannot_change_audit(
    admin_db: Database, app_db: Database, make_tenant: TenantFactory, statement: str
) -> None:
    tenant = await make_tenant()
    async with app_db.tenant_transaction(tenant) as session:
        await AuditRecorder(session, tenant).record(entry(str(uuid4())))
    with pytest.raises(DBAPIError, match="append-only"):
        async with admin_db.tenant_transaction(tenant) as session:
            await session.execute(text(statement))
