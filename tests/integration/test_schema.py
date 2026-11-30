"""The migrated schema matches the ORM, has RLS everywhere it should, and the runtime role is not
privileged."""

import pytest
from sqlalchemy import text

from hiring_platform.persistence.database import EXPECTED_ALEMBIC_REVISION, Database
from hiring_platform.persistence.models import Base

pytestmark = pytest.mark.integration

GLOBAL_TABLES = {"tenants", "api_keys", "alembic_version"}


async def test_models_match_migrated_columns(admin_db: Database) -> None:
    async with admin_db.session() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public'"
                )
            )
        ).all()
    database: dict[str, set[str]] = {}
    for table, column in rows:
        database.setdefault(table, set()).add(column)
    database.pop("alembic_version")
    models = {t.name: {c.name for c in t.columns} for t in Base.metadata.sorted_tables}
    assert models == database


async def test_every_tenant_table_forces_row_level_security(admin_db: Database) -> None:
    async with admin_db.session() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relkind = 'r'"
                )
            )
        ).all()
    for name, enabled, forced in rows:
        if name in GLOBAL_TABLES:
            continue
        assert enabled and forced, name


async def test_runtime_role_cannot_bypass_rls(app_db: Database) -> None:
    async with app_db.session() as session:
        bypass = await session.scalar(
            text("SELECT rolbypassrls OR rolsuper FROM pg_roles WHERE rolname = current_user")
        )
    assert bypass is False


async def test_runtime_role_has_no_access_to_api_keys(app_db: Database) -> None:
    async with app_db.session() as session:
        allowed = await session.scalar(
            text("SELECT has_table_privilege(current_user, 'api_keys', 'SELECT')")
        )
    assert allowed is False


async def test_probe_accepts_current_revision(app_db: Database) -> None:
    await app_db.probe()
    async with app_db.session() as session:
        revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
    assert revision == EXPECTED_ALEMBIC_REVISION
