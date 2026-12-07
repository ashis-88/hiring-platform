"""CV download, checks, storage and current-CV selection (Task 5.3, Requirement 7)."""

from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select

from fake_sources.state import FaultConfig
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import CandidateCV, SourceProviderSetting
from hiring_platform.protection.fields import is_sealed_object
from hiring_platform.protection.objects import read_cv
from hiring_platform.protection.session import committed_cipher
from tests.integration.helpers import NAUKRI, push
from tests.integration.world import World

pytestmark = pytest.mark.integration


async def push_scenario(world: World, app_db: Database, name: str) -> dict[str, Any]:
    loaded = await world.load_scenario(name)
    state = world.fake_state
    from fake_sources.providers import linkedin, naukri

    for item in loaded["profiles"]:
        listing = state.dataset.get(item["provider"], item["profile_id"])
        assert listing is not None
        render = naukri.render_profile if item["provider"] == NAUKRI else linkedin.render_profile
        await push(
            app_db, world.client.tenant_id, item["provider"], [render(listing, "http://fake")]
        )
    return loaded


async def cvs(app_db: Database, tenant: UUID) -> list[CandidateCV]:
    async with app_db.tenant_transaction(tenant) as session:
        return list((await session.scalars(select(CandidateCV))).all())


async def test_happy_path_cvs_are_stored_and_current(world: World, app_db: Database) -> None:
    loaded = await push_scenario(world, app_db, "happy_path")
    await world.worker.drain()
    rows = await cvs(app_db, world.client.tenant_id)
    assert len(rows) == len(loaded["profiles"])
    assert all(row.status == "accepted" and row.is_current for row in rows)
    cipher = await committed_cipher(app_db, world.client.tenant_id)
    for row in rows:
        assert row.object_key is not None
        # Stored sealed (V2 task 12): the object never holds the plaintext file.
        assert is_sealed_object(await world.storage.get(row.object_key))
        assert row.key_version == cipher.version
        content = await read_cv(world.storage, cipher, row)
        assert len(content) == row.size_bytes
        assert row.object_key.endswith(f"{row.sha256}.sealed")


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [("oversized_resume", "too_large"), ("disguised_resume", "type_mismatch")],
)
async def test_bad_files_are_rejected(
    world: World, app_db: Database, scenario: str, reason: str
) -> None:
    await push_scenario(world, app_db, scenario)
    await world.worker.drain()
    [row] = await cvs(app_db, world.client.tenant_id)
    assert (row.status, row.rejection_reason, row.is_current) == ("rejected", reason, False)
    assert row.object_key is None
    assert world.storage.objects == {}


async def test_missing_resume_fetches_nothing(world: World, app_db: Database) -> None:
    await push_scenario(world, app_db, "missing_resume")
    await world.worker.drain()
    assert await cvs(app_db, world.client.tenant_id) == []


async def test_auth_failure_disables_provider_and_notifies(world: World, app_db: Database) -> None:
    await push_scenario(world, app_db, "happy_path")
    world.fake_state.faults = FaultConfig(auth_fail=True, provider="naukri")
    await world.worker.drain()
    async with app_db.tenant_transaction(world.client.tenant_id) as session:
        setting = (await session.scalars(select(SourceProviderSetting))).one()
    assert (setting.provider, setting.enabled, setting.disabled_reason) == (
        "naukri",
        False,
        "auth_failed",
    )
    assert [category for _, category, _ in world.notifier.sent] == ["provider_disabled"]
    rows = await cvs(app_db, world.client.tenant_id)
    assert {row.provider for row in rows} == {"linkedin"}


async def test_newer_cv_becomes_current(world: World, app_db: Database) -> None:
    loaded = await push_scenario(world, app_db, "missing_email")
    await world.worker.drain()
    [first] = await cvs(app_db, world.client.tenant_id)
    item = loaded["profiles"][0]
    listing = world.fake_state.dataset.get(NAUKRI, item["profile_id"])
    assert listing is not None
    from fake_sources.dataset import ResumeBlob, resume_id_for
    from fake_sources.providers import naukri

    resume_id = resume_id_for(NAUKRI, listing.person)
    world.fake_state.dataset.resume_overrides[resume_id + "-v2"] = ResumeBlob(
        b"%PDF-1.7 updated resume", "application/pdf", "new.pdf"
    )
    payload = naukri.render_profile(listing, "http://fake")
    payload["resume"]["resumeId"] = resume_id + "-v2"
    await push(app_db, world.client.tenant_id, NAUKRI, [payload])
    await world.worker.drain()
    rows = {row.provider_resume_id: row for row in await cvs(app_db, world.client.tenant_id)}
    assert rows[resume_id + "-v2"].is_current
    assert not rows[first.provider_resume_id or ""].is_current
