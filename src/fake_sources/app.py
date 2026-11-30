"""Fake_Sources application: both fake partners plus unauthenticated admin routes.

Admin routes change the dataset and faults and send webhooks. They have no authentication, so
the service binds to localhost by default and must never be exposed.
"""

import random
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from fake_sources import push
from fake_sources.config import FakeSettings
from fake_sources.dataset import LINKEDIN, NAUKRI, default_dataset
from fake_sources.providers import linkedin, naukri
from fake_sources.scenarios import SCENARIOS
from fake_sources.state import FakeState, FaultConfig, get_state

admin = APIRouter(prefix="/admin", tags=["admin"])
State = Annotated[FakeState, Depends(get_state)]


class PushRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(pattern=r"^(naukri|linkedin)$")
    target_url: str = Field(min_length=8, max_length=2000)
    count: int = Field(default=5, ge=1, le=100)
    profile_ids: list[str] | None = Field(default=None, max_length=100)
    job_ref: str | None = Field(default=None, max_length=255)
    event_id: str | None = Field(default=None, max_length=255)


def _render(
    provider: str, state: FakeState, profile_id: str, job_ref: str | None
) -> dict[str, Any]:
    listing = state.dataset.get(provider, profile_id)
    if listing is None:
        raise HTTPException(status_code=404, detail=f"unknown {provider} profile {profile_id}")
    base = state.settings.public_base_url
    profile = (
        naukri.render_profile(listing, base)
        if provider == NAUKRI
        else linkedin.render_profile(listing, base)
    )
    if job_ref is not None and listing.raw_override is None:
        profile["jobRef" if provider == NAUKRI else "jobPostingUrn"] = job_ref
    return profile


@admin.post("/reset")
async def reset(state: State, seed: int | None = None, size: int | None = None) -> dict[str, Any]:
    effective_seed = state.settings.seed if seed is None else seed
    state.dataset = default_dataset(
        effective_seed, state.settings.dataset_size if size is None else size
    )
    state.faults = FaultConfig()
    state.random = random.Random(effective_seed)
    return {
        "seed": effective_seed,
        "naukri": len(state.dataset.listings[NAUKRI]),
        "linkedin": len(state.dataset.listings[LINKEDIN]),
    }


@admin.get("/scenarios")
async def list_scenarios() -> dict[str, Any]:
    return {"scenarios": sorted(SCENARIOS)}


@admin.post("/scenarios/{name}")
async def load_scenario(name: str, state: State, seed: int | None = None) -> dict[str, Any]:
    builder = SCENARIOS.get(name)
    if builder is None:
        raise HTTPException(status_code=404, detail=f"unknown scenario {name}")
    scenario = builder(state.settings.seed if seed is None else seed)
    state.dataset = scenario.dataset
    state.faults = scenario.faults or FaultConfig()
    return {
        "name": scenario.name,
        "description": scenario.description,
        "profiles": [
            {"provider": e.provider, "profile_id": e.profile_id, "expectation": e.expectation}
            for e in scenario.expectations
        ],
        "faults": state.faults.model_dump(),
    }


@admin.get("/faults")
async def get_faults(state: State) -> FaultConfig:
    return state.faults


@admin.put("/faults")
async def set_faults(body: FaultConfig, state: State) -> FaultConfig:
    state.faults = body
    return state.faults


@admin.post("/push")
async def push_profiles(body: PushRequest, state: State) -> dict[str, Any]:
    listings = state.dataset.ordered(body.provider)
    profile_ids = body.profile_ids or [item.profile_id for item in listings[: body.count]]
    profiles = [_render(body.provider, state, pid, body.job_ref) for pid in profile_ids]
    event_id = body.event_id or f"{body.provider[:2]}-evt-{uuid4().hex[:16]}"
    if body.provider == NAUKRI:
        payload = naukri.webhook_body(event_id, body.job_ref, profiles)
        secret = state.settings.naukri_webhook_secret
    else:
        payload = linkedin.webhook_body(event_id, body.job_ref, profiles)
        secret = state.settings.linkedin_webhook_secret
    response = await push.deliver(
        target_url=body.target_url, secret=secret, payload=payload, client=state.push_client
    )
    return {
        "event_id": event_id,
        "status_code": response.status_code,
        "profile_ids": profile_ids,
    }


def create_app(settings: FakeSettings | None = None) -> FastAPI:
    active = settings or FakeSettings()
    app = FastAPI(title="fake-sources", version="1", docs_url="/docs", redoc_url=None)
    app.state.fake = FakeState(
        settings=active,
        dataset=default_dataset(active.seed, active.dataset_size),
        random=random.Random(active.seed),
    )
    app.include_router(naukri.router)
    app.include_router(linkedin.router)
    app.include_router(admin)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app
