"""Validated service configuration.

Every external dependency has a ``*_backend`` setting. ``local`` selects the bundled adapter for
development and tests; ``injected`` means the deployment supplies a real implementation. The
container refuses to start in staging or production while any backend is ``local``.
"""

from functools import lru_cache

from pydantic import Field, PostgresDsn, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from hiring_platform import __version__
from hiring_platform.domain.enums import Backend, Environment


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HIRING_PLATFORM_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    app_name: str = "hiring-platform"
    app_version: str = __version__
    environment: Environment = "local"
    log_level: str = Field(default="INFO", pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$")
    api_v1_prefix: str = Field(default="/v1", pattern=r"^/[a-z0-9]+$")
    host: str = "127.0.0.1"
    port: int = Field(default=8200, ge=1, le=65535)

    database_url: PostgresDsn = PostgresDsn(
        "postgresql+psycopg://hiring_platform:hiring_platform@localhost:5434/hiring_platform"
    )
    database_pool_size: int = Field(default=5, ge=1, le=100)
    database_max_overflow: int = Field(default=5, ge=0, le=100)
    database_pool_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    database_connect_timeout_seconds: int = Field(default=5, ge=1, le=60)
    readiness_timeout_seconds: float = Field(default=3.0, gt=0, le=30)

    secret_provider_backend: Backend = "local"
    operator_notifier_backend: Backend = "local"
    object_storage_backend: Backend = "local"
    object_storage_path: str = "var/objects"

    worker_interval_seconds: float = Field(default=5.0, gt=0, le=3600)
    worker_lease_seconds: int = Field(default=120, ge=10, le=3600)
    worker_batch_size: int = Field(default=20, ge=1, le=500)

    webhook_timestamp_tolerance_seconds: int = Field(default=300, ge=30, le=3600)
    webhook_max_body_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)

    # `local` points the partner adapters at Fake_Sources; `injected` requires real partner
    # endpoints (https, not loopback). Partner credentials are secret names, never values.
    source_api_backend: Backend = "local"
    naukri_base_url: str = "http://127.0.0.1:8300/naukri/v1"
    linkedin_base_url: str = "http://127.0.0.1:8300/linkedin/v2"
    naukri_api_key_secret: str = "naukri-api-key"
    linkedin_api_token_secret: str = "linkedin-api-token"
    provider_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    provider_max_attempts: int = Field(default=5, ge=1, le=10)
    provider_backoff_base_seconds: float = Field(default=1.0, ge=0, le=60)
    provider_backoff_cap_seconds: float = Field(default=60.0, ge=0, le=600)

    # Outreach_Service intake. The token is a secret name; the principal behind it must hold the
    # ``upstream_system`` role and ``outreach:write`` scope there.
    outreach_base_url: str = "http://127.0.0.1:8000/v1"
    outreach_token_secret: str = "outreach-api-token"
    outreach_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    # Downstream handoff (Phase B): a second Outreach_Service credential, for a principal with the
    # ``downstream_service`` role, used for GET /outreach-records/{id}/handoff. Per-tenant
    # status-event signing secrets are named ``outreach-status-webhook-{tenant_id}``.
    outreach_downstream_token_secret: str = "outreach-downstream-token"

    # Interview Agent. `local` selects the in-process fake (local/test only); `injected` uses the
    # HTTP adapter against `interview_agent_base_url` (HTTPS in staging/production). The API key is
    # a secret name. Keep the timeout below `worker_lease_seconds`.
    interview_agent_backend: Backend = "local"
    interview_agent_base_url: str = "http://127.0.0.1:8100"
    interview_agent_api_key_secret: str = "interview-agent-api-key"
    interview_agent_timeout_seconds: float = Field(default=60.0, gt=0, le=300)
    local_interview_agent_complete_after_seconds: float = Field(default=60.0, ge=0, le=86400)
    # Interview scheduling: the agent session is prepared this long before the slot starts.
    interview_prepare_lead_minutes: int = Field(default=10, ge=1, le=1440)
    # An interview not started by slot start + grace is failed (start_window_missed), never late.
    interview_start_grace_minutes: int = Field(default=15, ge=0, le=240)
    interview_status_poll_seconds: float = Field(default=30.0, ge=1, le=3600)
    interview_report_poll_seconds: float = Field(default=30.0, ge=1, le=3600)
    # Wait this long after the agent reports `completed` for the report before failing.
    interview_report_timeout_minutes: int = Field(default=60, ge=1, le=10080)
    # Fail a session still running this long after slot start + duration.
    interview_overrun_minutes: int = Field(default=60, ge=1, le=1440)
    # Transient prepare/start failures: exponential backoff with ±25 % jitter, then failure.
    interview_max_attempts: int = Field(default=5, ge=1, le=20)
    interview_retry_base_seconds: float = Field(default=15.0, ge=1, le=600)
    interview_retry_cap_seconds: float = Field(default=300.0, ge=1, le=3600)

    @field_validator("database_url")
    @classmethod
    def _require_psycopg_driver(cls, value: PostgresDsn) -> PostgresDsn:
        if value.scheme != "postgresql+psycopg":
            raise ValueError("database_url must use the postgresql+psycopg driver")
        return value

    @model_validator(mode="after")
    def _interview_calls_fit_in_lease(self) -> "Settings":
        # One scheduler step makes at most one handoff call and one agent call under a lease. If
        # they could outlast it, a second worker could take the row over mid-``start``.
        if (
            self.interview_agent_timeout_seconds + self.outreach_timeout_seconds
            >= self.worker_lease_seconds
        ):
            raise ValueError(
                "interview_agent_timeout_seconds + outreach_timeout_seconds must be below "
                "worker_lease_seconds"
            )
        return self

    def local_backends(self) -> tuple[str, ...]:
        """Names of every backend setting that selects a local-only adapter."""

        return tuple(
            name
            for name, value in self.model_dump().items()
            if name.endswith("_backend") and value == "local"
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
