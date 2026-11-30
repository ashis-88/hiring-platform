"""Process state for the fake partners: settings, the current dataset and fault settings."""

import random as random_module
from dataclasses import dataclass, field

import httpx
from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field

from fake_sources.config import FakeSettings
from fake_sources.dataset import Dataset


class FaultConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str | None = Field(default=None, pattern=r"^(naukri|linkedin)$")
    error_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    latency_ms: int = Field(default=0, ge=0, le=30_000)
    burst_429: int = Field(default=0, ge=0, le=1000)
    retry_after_seconds: int = Field(default=1, ge=0, le=3600)
    auth_fail: bool = False


@dataclass
class FakeState:
    settings: FakeSettings
    dataset: Dataset
    faults: FaultConfig = field(default_factory=FaultConfig)
    random: random_module.Random = field(default_factory=lambda: random_module.Random(0))
    requests_served: int = 0
    # Tests inject an ASGI-transport client so pushes reach an in-process Hiring Platform.
    push_client: httpx.AsyncClient | None = None


def get_state(request: Request) -> FakeState:
    state: FakeState = request.app.state.fake
    return state
