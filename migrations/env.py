"""Alembic environment. Migrations run synchronously with the psycopg driver as the migrator role.

The URL comes from ``HIRING_PLATFORM_MIGRATION_DATABASE_URL`` when set, otherwise from the service
setting ``HIRING_PLATFORM_DATABASE_URL``. Deployments should use a separate migrator credential.
"""

import os

from alembic import context
from sqlalchemy import create_engine, pool

from hiring_platform.config import Settings

config = context.config


def _database_url() -> str:
    return os.environ.get("HIRING_PLATFORM_MIGRATION_DATABASE_URL") or str(Settings().database_url)


def run_migrations_offline() -> None:
    context.configure(url=_database_url(), literal_binds=True, transaction_per_migration=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_database_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, transaction_per_migration=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
