"""``hiring-platform-seed``: provision the runtime login role and create a demo tenant.

Runs with the migrator connection (``HIRING_PLATFORM_MIGRATION_DATABASE_URL``) after
``alembic upgrade head``. Idempotent: running it again changes nothing that already exists.

Creates:

- the runtime login role (``HIRING_PLATFORM_APP_LOGIN``, default ``hiring_app_login``) as a member
  of ``hiring_app``, with password ``HIRING_PLATFORM_APP_PASSWORD``;
- the demo tenant ``00000000-0000-4000-8000-000000000001``;
- recruiter and operator API keys, taken from ``HIRING_PLATFORM_DEMO_RECRUITER_KEY`` and
  ``HIRING_PLATFORM_DEMO_OPERATOR_KEY`` when set (so a compose stack has known keys), otherwise
  generated and printed once;
- an open demo job with Naukri and LinkedIn job references and one sourcing query per partner.

Refuses to run in staging or production.
"""

import asyncio
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select, text

from hiring_platform.config import Settings
from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import PRODUCTION_LIKE_ENVIRONMENTS, Role, SourceProvider
from hiring_platform.jobs.contracts import JobCreate, ProviderRefIn
from hiring_platform.jobs.service import JobService
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import JobOpening
from hiring_platform.security.api_keys import KEY_PREFIX, digest_api_key, generate_api_key
from hiring_platform.sourcing.queries import SourcingQueryIn, SourcingQueryService

DEMO_TENANT = UUID("00000000-0000-4000-8000-000000000001")
DEMO_JOB_TITLE = "Senior Java Developer (demo)"
NAUKRI_JOB_REF = "NKJOB-DEMO"
LINKEDIN_JOB_REF = "urn:li:jobPosting:demo"
_ROLE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _slots() -> list[dict[str, object]]:
    today = datetime.now(UTC).date()
    return [
        {
            "local_start": f"{today + timedelta(days=offset)}T{hour:02d}:00",
            "timezone_name": "Asia/Kolkata",
            "duration_minutes": 45,
        }
        for offset in (3, 4, 5)
        for hour in (11, 15)
    ]


async def provision_login(db: Database, login: str, password: str) -> None:
    if not _ROLE_NAME.fullmatch(login):
        raise SystemExit("HIRING_PLATFORM_APP_LOGIN is not a valid role name")
    async with db.session() as session:
        exists = await session.scalar(
            text("SELECT 1 FROM pg_roles WHERE rolname = :name"), {"name": login}
        )
        quoted = password.replace("'", "''")
        if exists:
            await session.execute(text(f"ALTER ROLE {login} WITH LOGIN PASSWORD '{quoted}'"))
        else:
            await session.execute(
                text(f"CREATE ROLE {login} LOGIN PASSWORD '{quoted}' IN ROLE hiring_app")
            )


async def ensure_key(db: Database, role: Role, label: str, supplied: str | None) -> str | None:
    """Return a newly created plaintext key, or ``None`` when the key already existed."""

    async with db.session() as session:
        existing = await session.scalar(
            text(
                "SELECT id FROM api_keys WHERE tenant_id = :t AND label = :l AND revoked_at IS NULL"
            ),
            {"t": DEMO_TENANT, "l": label},
        )
        if existing is not None:
            return None
        if supplied is not None and not supplied.startswith(KEY_PREFIX):
            raise SystemExit(f"demo keys must start with {KEY_PREFIX!r}")
        plaintext = supplied or generate_api_key()
        await session.execute(
            text(
                "INSERT INTO api_keys (id, tenant_id, digest, role, label) "
                "VALUES (:id, :t, :d, :r, :l)"
            ),
            {"id": uuid4(), "t": DEMO_TENANT, "d": digest_api_key(plaintext), "r": role.value,
             "l": label},
        )  # fmt: skip
        return plaintext


async def ensure_demo_job(db: Database) -> UUID:
    actor = Actor(tenant_id=DEMO_TENANT, label="system:seed", correlation_id=uuid4())
    async with db.tenant_transaction(DEMO_TENANT) as session:
        existing = await session.scalar(
            select(JobOpening.id).where(
                JobOpening.tenant_id == DEMO_TENANT, JobOpening.title == DEMO_JOB_TITLE
            )
        )
    if existing is not None:
        return existing
    jobs = JobService(db)
    job = await jobs.create(
        actor,
        JobCreate.model_validate(
            {
                "title": DEMO_JOB_TITLE,
                "jd_full_text": (
                    "We are hiring a Senior Java Developer to build and run Spring Boot "
                    "microservices on AWS for our payments platform. You will design services, "
                    "own them in production and mentor other engineers."
                ),
                "role_title": "Senior Java Developer",
                "company_name": "Acme Payments",
                "company_location": "Bengaluru, India",
                "seniority": "Senior",
                "required_skills": [
                    {"requirement_id": "java", "name": "Java", "minimum_years": 4},
                    {"requirement_id": "spring-boot", "name": "Spring Boot"},
                ],
                "preferred_skills": [
                    {"requirement_id": "aws", "name": "AWS"},
                    {"requirement_id": "microservices", "name": "Microservices"},
                ],
                "slots": _slots(),
                "match_filter": {"min_years": "3", "max_years": "12", "min_required_skills": 1},
                "forwarding_mode": "manual_approval",
            }
        ),
    )
    await jobs.set_provider_refs(
        actor,
        job.id,
        [
            ProviderRefIn(provider=SourceProvider.NAUKRI, external_job_ref=NAUKRI_JOB_REF),
            ProviderRefIn(provider=SourceProvider.LINKEDIN, external_job_ref=LINKEDIN_JOB_REF),
        ],
    )
    await jobs.open(actor, job.id, None)
    queries = SourcingQueryService(db)
    for provider in SourceProvider:
        await queries.create(
            actor,
            job.id,
            SourcingQueryIn(
                provider=provider,
                keywords=("java",),
                locations=("Bengaluru",),
                result_cap=50,
                interval_minutes=60,
            ),
        )
    return job.id


async def _main() -> int:
    url = os.environ.get("HIRING_PLATFORM_MIGRATION_DATABASE_URL")
    if not url:
        print("set HIRING_PLATFORM_MIGRATION_DATABASE_URL", file=sys.stderr)
        return 2
    settings = Settings(database_url=url)  # type: ignore[arg-type]
    if settings.environment in PRODUCTION_LIKE_ENVIRONMENTS:
        print("refusing to seed demo data in a production-like environment", file=sys.stderr)
        return 2
    db = Database(settings)
    try:
        password = os.environ.get("HIRING_PLATFORM_APP_PASSWORD")
        if password:
            await provision_login(
                db, os.environ.get("HIRING_PLATFORM_APP_LOGIN", "hiring_app_login"), password
            )
        async with db.session() as session:
            await session.execute(
                text("INSERT INTO tenants (id, name) VALUES (:id, 'Demo') ON CONFLICT DO NOTHING"),
                {"id": DEMO_TENANT},
            )
        created = {
            "recruiter": await ensure_key(
                db, Role.RECRUITER, "demo-recruiter",
                os.environ.get("HIRING_PLATFORM_DEMO_RECRUITER_KEY"),
            ),
            "operator": await ensure_key(
                db, Role.OPERATOR, "demo-operator",
                os.environ.get("HIRING_PLATFORM_DEMO_OPERATOR_KEY"),
            ),
        }  # fmt: skip
        job_id = await ensure_demo_job(db)
    finally:
        await db.dispose()
    print(f"tenant: {DEMO_TENANT}")
    print(f"demo job: {job_id} (naukri ref {NAUKRI_JOB_REF}, linkedin ref {LINKEDIN_JOB_REF})")
    for role, key in created.items():
        if key is not None and not os.environ.get(f"HIRING_PLATFORM_DEMO_{role.upper()}_KEY"):
            print(f"{role} API key (shown once): {key}")
    print(
        "webhook secrets: HIRING_PLATFORM_SECRET_WEBHOOK_NAUKRI_"
        f"{str(DEMO_TENANT).replace('-', '_').upper()} and ..._LINKEDIN_..."
    )
    return 0


def run() -> None:
    if sys.platform == "win32":
        raise SystemExit(asyncio.run(_main(), loop_factory=asyncio.SelectorEventLoop))
    raise SystemExit(asyncio.run(_main()))


if __name__ == "__main__":
    run()
