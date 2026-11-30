from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from fake_sources.app import create_app
from fake_sources.config import FakeSettings
from fake_sources.state import FakeState

NAUKRI_HEADERS = {"X-Api-Key": "fake-naukri-key"}
LINKEDIN_HEADERS = {"Authorization": "Bearer fake-linkedin-token"}


@pytest.fixture
def fake_settings() -> FakeSettings:
    return FakeSettings(dataset_size=60, seed=7)


@pytest.fixture
def fake(fake_settings: FakeSettings) -> Iterator[TestClient]:
    with TestClient(create_app(fake_settings)) as client:
        yield client


def state_of(client: TestClient) -> FakeState:
    state: FakeState = client.app.state.fake  # type: ignore[attr-defined]
    return state
