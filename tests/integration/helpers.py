"""Helpers for pipeline tests: partner payloads from Fake_Sources renderers, pushed into the raw
store the same way the webhook route does."""

from typing import Any
from uuid import UUID, uuid4

from fake_sources.dataset import LINKEDIN, NAUKRI, Listing, profile_id_for
from fake_sources.generator import Person, PersonGenerator
from fake_sources.providers import linkedin as fake_linkedin
from fake_sources.providers import naukri as fake_naukri
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.ingestion.raw_store import store_push_batch
from hiring_platform.persistence.database import Database
from hiring_platform.sourcing.ports import WebhookBatch, WebhookProfile

BASE = "http://fake"


def people(seed: int, count: int) -> list[Person]:
    generator = PersonGenerator(seed)
    return [
        generator.person(family="java_backend", city="Bengaluru", experience_months=60 + i * 5)
        for i in range(count)
    ]


def render(provider: str, person: Person, **overrides: Any) -> dict[str, Any]:
    listing = Listing(provider, profile_id_for(provider, person), person)
    module = fake_naukri if provider == NAUKRI else fake_linkedin
    payload = module.render_profile(listing, BASE)
    payload.update(overrides)
    return payload


async def push(
    db: Database,
    tenant_id: UUID,
    provider: str,
    payloads: list[dict[str, Any]],
    *,
    job_ref: str | None = None,
    event_id: str | None = None,
) -> list[UUID]:
    id_key = "profileId" if provider == NAUKRI else "id"
    batch = WebhookBatch(
        event_id=event_id or f"evt-{uuid4().hex}",
        profiles=tuple(
            WebhookProfile(payload=p, source_profile_id=p.get(id_key), job_ref=job_ref)
            for p in payloads
        ),
    )
    async with db.tenant_transaction(tenant_id) as session:
        result = await store_push_batch(
            session,
            tenant_id=tenant_id,
            provider=SourceProvider(provider),
            batch=batch,
            correlation_id=uuid4(),
        )
    return list(result.record_ids)


__all__ = ["LINKEDIN", "NAUKRI", "people", "push", "render"]
