"""Adapters under test talk real HTTP to the Fake_Sources ASGI app, with no network."""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx
import pytest
from fastapi import FastAPI

from fake_sources.app import create_app as create_fake
from fake_sources.config import FakeSettings
from fake_sources.state import FakeState
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.security.secrets import SecretNotFoundError, SecretValue
from hiring_platform.sourcing.http import ProviderHttp, RetryPolicy
from hiring_platform.sourcing.linkedin import LinkedInAdapter
from hiring_platform.sourcing.naukri import NaukriAdapter


class StaticSecrets:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def get(self, name: str) -> SecretValue:
        if name not in self.values:
            raise SecretNotFoundError(name)
        return SecretValue(self.values[name])

    def probe(self) -> None:
        return None


@dataclass
class SleepRecorder:
    delays: list[float] = field(default_factory=list)

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


@dataclass
class Adapters:
    fake: FastAPI
    naukri: NaukriAdapter
    linkedin: LinkedInAdapter
    sleeps: SleepRecorder
    client: httpx.AsyncClient

    @property
    def state(self) -> FakeState:
        state: FakeState = self.fake.state.fake
        return state

    def adapter(self, provider: SourceProvider) -> NaukriAdapter | LinkedInAdapter:
        return self.naukri if provider is SourceProvider.NAUKRI else self.linkedin


@pytest.fixture
async def adapters() -> AsyncIterator[Adapters]:
    fake = create_fake(FakeSettings(dataset_size=60, seed=11))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake), base_url="http://fake")
    secrets = StaticSecrets(
        {"naukri-api-key": "fake-naukri-key", "linkedin-api-token": "fake-linkedin-token"}
    )
    sleeps = SleepRecorder()
    policy = RetryPolicy(max_attempts=4, base_seconds=0.5, cap_seconds=4)
    yield Adapters(
        fake=fake,
        naukri=NaukriAdapter(
            ProviderHttp(client, "naukri", policy, sleep=sleeps),
            base_url="http://fake/naukri/v1",
            secrets=secrets,
            api_key_secret="naukri-api-key",
        ),
        linkedin=LinkedInAdapter(
            ProviderHttp(client, "linkedin", policy, sleep=sleeps),
            base_url="http://fake/linkedin/v2",
            secrets=secrets,
            api_token_secret="linkedin-api-token",
        ),
        sleeps=sleeps,
        client=client,
    )
    await client.aclose()
