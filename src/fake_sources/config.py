"""Fake_Sources settings (prefix ``FAKE_SOURCES_``). Defaults are development values only."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class FakeSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FAKE_SOURCES_", extra="ignore", frozen=True)

    host: str = "127.0.0.1"
    port: int = Field(default=8300, ge=1, le=65535)
    seed: int = 20250101
    dataset_size: int = Field(default=200, ge=0, le=5000)
    public_base_url: str = "http://127.0.0.1:8300"

    naukri_api_key: str = "fake-naukri-key"
    linkedin_api_token: str = "fake-linkedin-token"
    naukri_webhook_secret: str = "fake-naukri-webhook-secret"
    linkedin_webhook_secret: str = "fake-linkedin-webhook-secret"
