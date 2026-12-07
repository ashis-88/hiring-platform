"""Shared test configuration: event loop, Hypothesis profiles and the disposable PostgreSQL.

The database fixture lives here rather than under ``tests/integration`` because later property
suites are database-backed too, and a session-scoped container should start once.
"""

import asyncio
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from hypothesis import settings

# psycopg's async driver cannot use the Proactor loop that Windows selects by default.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore[attr-defined]

settings.register_profile("dev", max_examples=25, deadline=None)
settings.register_profile("ci", max_examples=100, deadline=None)
settings.load_profile(os.getenv("HYPOTHESIS_PROFILE", "ci"))

# The local key wrapper's key-encrypting key (V2 task 12). Synthetic and public: tests only.
TEST_DATA_KEK = "dGVzdC1vbmx5LWtlay1mb3ItcHl0ZXN0LXN1aXRlISE="
os.environ.setdefault("HIRING_PLATFORM_SECRET_DATA_KEK", TEST_DATA_KEK)

APP_LOGIN = "hiring_app_login"
APP_PASSWORD = "hiring_app_login"


@dataclass(frozen=True, slots=True)
class PostgresUrls:
    """``admin`` is the migrator (table owner); ``application`` is the RLS-bound runtime role."""

    admin: str
    application: str


def _run_migrations(admin_url: str) -> None:
    previous = os.environ.get("HIRING_PLATFORM_MIGRATION_DATABASE_URL")
    os.environ["HIRING_PLATFORM_MIGRATION_DATABASE_URL"] = admin_url
    try:
        command.upgrade(Config("alembic.ini"), "head")
    finally:
        if previous is None:
            os.environ.pop("HIRING_PLATFORM_MIGRATION_DATABASE_URL", None)
        else:
            os.environ["HIRING_PLATFORM_MIGRATION_DATABASE_URL"] = previous


def _provision_app_login(admin_dsn: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True) as connection:
        exists = connection.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (APP_LOGIN,)
        ).fetchone()
        if not exists:
            connection.execute(
                f"CREATE ROLE {APP_LOGIN} LOGIN PASSWORD '{APP_PASSWORD}' IN ROLE hiring_app"
            )


@pytest.fixture(scope="session")
def postgres_urls() -> Iterator[PostgresUrls]:
    supplied_admin = os.getenv("TEST_DATABASE_URL")
    if supplied_admin:
        application = os.getenv("TEST_DATABASE_APP_URL")
        if not application:
            pytest.fail("TEST_DATABASE_APP_URL is required with TEST_DATABASE_URL")
        _run_migrations(supplied_admin)
        yield PostgresUrls(admin=supplied_admin, application=application)
        return

    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker CLI is unavailable")
    probe = subprocess.run(
        [docker, "version"], check=False, capture_output=True, text=True, timeout=30
    )
    if probe.returncode != 0:
        pytest.skip(f"Docker daemon is unavailable: {probe.stderr.strip()[:200]}")

    name = f"hiring-platform-test-{uuid4().hex[:12]}"
    started = subprocess.run(
        [
            docker, "run", "-d", "--rm", "--name", name,
            "-e", "POSTGRES_USER=hiring_platform",
            "-e", "POSTGRES_PASSWORD=hiring_platform",
            "-e", "POSTGRES_DB=hiring_platform",
            "-p", "127.0.0.1::5432",
            "postgres:16-alpine",
        ],
        check=False, capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    if started.returncode != 0:
        pytest.fail(f"could not start PostgreSQL: {started.stderr.strip()[:500]}")
    try:
        mapping = subprocess.run(
            [docker, "port", name, "5432/tcp"],
            check=True, capture_output=True, text=True, timeout=30,
        ).stdout.strip().splitlines()[0]  # fmt: skip
        port = int(mapping.rsplit(":", 1)[1])
        admin_dsn = (
            f"host=127.0.0.1 port={port} dbname=hiring_platform user=hiring_platform "
            "password=hiring_platform connect_timeout=2"
        )
        deadline = time.monotonic() + 60
        last_error = "PostgreSQL did not start"
        while True:
            try:
                with psycopg.connect(admin_dsn) as connection:
                    connection.execute("SELECT 1")
                break
            except psycopg.OperationalError as exc:
                last_error = str(exc)
                if time.monotonic() > deadline:
                    pytest.fail(f"PostgreSQL was not ready: {last_error}")
                time.sleep(0.5)

        admin_url = (
            f"postgresql+psycopg://hiring_platform:hiring_platform@127.0.0.1:{port}/hiring_platform"
        )
        _run_migrations(admin_url)
        _provision_app_login(admin_dsn)
        yield PostgresUrls(
            admin=admin_url,
            application=(
                f"postgresql+psycopg://{APP_LOGIN}:{APP_PASSWORD}@127.0.0.1:{port}/hiring_platform"
            ),
        )
    finally:
        subprocess.run(
            [docker, "stop", "--time", "2", name], check=False, capture_output=True, timeout=60
        )
