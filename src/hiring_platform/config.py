"""Validated service configuration.

Every external dependency has a ``*_backend`` setting. ``local`` selects the bundled adapter for
development and tests; ``injected`` means the deployment supplies a real implementation. The
container refuses to start in staging or production while any backend is ``local``.
"""

from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PostgresDsn, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from hiring_platform import __version__
from hiring_platform.domain.enums import PRODUCTION_LIKE_ENVIRONMENTS, Backend, Environment
from hiring_platform.security.secrets import validate_secret_name


class WorkloadClientPolicy(BaseModel):
    """One calling workload this service accepts, and the scopes it may hold here."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    min_credential_version: int = Field(default=1, ge=1)
    scopes: tuple[str, ...] = ()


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

    # Provider connectors (V2 task 13; docs/provider-connectors.md). With
    # ``source_api_backend = "injected"`` the official partner connectors are built from these
    # contract files; the bundled ones are UNCERTIFIED assumptions and production refuses them.
    naukri_contract_path: str = "contracts/partners/naukri/naukri-partner.v0.contract.json"
    linkedin_contract_path: str = "contracts/partners/linkedin/linkedin-partner.v0.contract.json"
    # Partner credential secret names: ``{template}-v{version}``; ``{tenant_id}`` makes them
    # tenant-held (LD-19). The value is the API key, or JSON (see connectors/credentials.py).
    # Rotation: stage the next secret, set ``*_next_credential_version``, rotate at the partner,
    # then promote. Both versions are accepted meanwhile.
    naukri_credential_secret: str = "naukri-partner-{tenant_id}"
    linkedin_credential_secret: str = "linkedin-partner-{tenant_id}"
    naukri_credential_version: int = Field(default=1, ge=1, le=1000)
    naukri_next_credential_version: int | None = Field(default=None, ge=1, le=1000)
    linkedin_credential_version: int = Field(default=1, ge=1, le=1000)
    linkedin_next_credential_version: int | None = Field(default=None, ge=1, le=1000)
    # Partner webhook signing secrets, versioned the same way. (The Fake_Sources interim scheme
    # keeps the unversioned ``webhook-{provider}-{tenant_id}``.)
    naukri_webhook_secret: str = "webhook-naukri-{tenant_id}"
    linkedin_webhook_secret: str = "webhook-linkedin-{tenant_id}"
    naukri_webhook_secret_version: int = Field(default=1, ge=1, le=1000)
    naukri_next_webhook_secret_version: int | None = Field(default=None, ge=1, le=1000)
    linkedin_webhook_secret_version: int = Field(default=1, ge=1, le=1000)
    linkedin_next_webhook_secret_version: int | None = Field(default=None, ge=1, le=1000)
    # A partner 429 with a Retry-After up to this long is waited out inline; longer reschedules.
    connector_max_inline_retry_after_seconds: float = Field(default=10.0, ge=0, le=120)
    connector_health_window_minutes: int = Field(default=60, ge=5, le=1440)
    connector_credential_expiry_warning_days: int = Field(default=14, ge=1, le=365)
    connector_webhook_lag_warning_seconds: int = Field(default=900, ge=1, le=86400)
    # Reconciliation: every interval, compare the provider's records changed in the last window
    # with local records. Discrepancies are recorded for operators; nothing is deleted.
    connector_reconciliation_interval_minutes: int = Field(default=360, ge=5, le=10080)
    connector_reconciliation_window_hours: int = Field(default=24, ge=1, le=720)
    # Records changed this close to the window edges are not reported as extra or missing.
    connector_reconciliation_edge_minutes: int = Field(default=30, ge=0, le=1440)
    connector_reconciliation_max_pages: int = Field(default=50, ge=1, le=1000)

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

    # Workload identity (V2 task 4.1; AI HRMS docs/workload-identity.md). ``static`` keeps the
    # legacy keys above; ``dual`` sends OAuth2 client-credentials tokens, falls back to the static
    # key when no token can be obtained, and accepts both inbound with every static use audited;
    # ``oauth2`` uses tokens only. Staging and production refuse ``static``. The client secret or
    # private key is a secret *name*, resolved through the secret provider on every token fetch.
    workload_auth_mode: Literal["static", "dual", "oauth2"] = "static"
    workload_issuer: str | None = None
    workload_jwks_url: str | None = None
    workload_token_endpoint: str | None = None
    workload_client_id: str = Field(default="hiring-platform", min_length=1, max_length=255)
    workload_audience: str = Field(default="hiring-platform", min_length=1, max_length=255)
    workload_client_auth_method: Literal[
        "client_secret_basic", "client_secret_post", "private_key_jwt"
    ] = "client_secret_basic"
    workload_client_secret_name: str = "workload-client-secret"
    workload_private_key_secret_name: str = "workload-private-key"
    workload_private_key_id: str | None = None
    workload_private_key_algorithm: Literal["RS256", "PS256", "ES256"] = "RS256"
    # Callers this service accepts: ``{"candidate-engagement": {"min_credential_version": 1,
    # "scopes": ["hiring:status.write"]}}``. Raising a minimum revokes older credentials.
    workload_allowed_clients: dict[str, WorkloadClientPolicy] = Field(default_factory=dict)
    workload_leeway_seconds: int = Field(default=60, ge=0, le=300)
    workload_max_token_lifetime_seconds: int = Field(default=3600, ge=60, le=86400)
    workload_token_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    outreach_workload_audience: str = Field(default="candidate-engagement", min_length=1)
    interview_agent_workload_audience: str = Field(default="interview-execution", min_length=1)

    # Data protection (V2 task 12; docs/data-protection.md). Tenant data and blind-index keys are
    # stored wrapped. ``local`` wraps them with a 32-byte key-encrypting key (base64) read from the
    # secret provider under ``data_kek_secret`` (local/test only); ``injected`` requires the
    # deployment to supply a managed KMS ``KeyWrapperPort``. Staging/production refuse ``local``.
    key_wrapper_backend: Backend = "local"
    data_kek_secret: str = "data-kek"
    # Rows per batch for encrypting legacy plaintext and re-encrypting after a key rotation.
    data_protection_backfill_batch_size: int = Field(default=100, ge=1, le=5000)
    # Retention sweep: purge values past their tenant retention period (legal holds win).
    retention_sweep_enabled: bool = True
    retention_sweep_interval_minutes: int = Field(default=60, ge=1, le=10080)
    retention_batch_size: int = Field(default=200, ge=1, le=5000)

    @field_validator("data_kek_secret")
    @classmethod
    def _valid_kek_secret_name(cls, value: str) -> str:
        return validate_secret_name(value)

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
        # A token fetch (two attempts at most) can precede either call when the cache is cold.
        if self.workload_auth_mode != "static" and (
            self.interview_agent_timeout_seconds
            + self.outreach_timeout_seconds
            + 2 * self.workload_token_timeout_seconds
            >= self.worker_lease_seconds
        ):
            raise ValueError(
                "interview_agent_timeout_seconds + outreach_timeout_seconds + "
                "2 * workload_token_timeout_seconds must be below worker_lease_seconds"
            )
        return self

    @model_validator(mode="after")
    def _workload_identity(self) -> "Settings":
        production_like = self.environment in PRODUCTION_LIKE_ENVIRONMENTS
        if self.workload_auth_mode == "static":
            if production_like:
                raise ValueError(
                    "workload_auth_mode=static is refused in staging and production; "
                    "use dual or oauth2"
                )
            return self
        endpoints = {
            "workload_issuer": self.workload_issuer,
            "workload_jwks_url": self.workload_jwks_url,
            "workload_token_endpoint": self.workload_token_endpoint,
        }
        missing = [name for name, value in endpoints.items() if not value]
        if missing:
            raise ValueError(
                f"workload_auth_mode={self.workload_auth_mode} requires {', '.join(missing)}"
            )
        if production_like and not all(
            str(value).startswith("https://") for value in endpoints.values()
        ):
            raise ValueError("workload identity endpoints must use https in staging and production")
        return self

    @model_validator(mode="after")
    def _connector_credentials(self) -> "Settings":
        templates = {
            "naukri_credential_secret": self.naukri_credential_secret,
            "linkedin_credential_secret": self.linkedin_credential_secret,
            "naukri_webhook_secret": self.naukri_webhook_secret,
            "linkedin_webhook_secret": self.linkedin_webhook_secret,
        }
        for name, template in templates.items():
            try:
                validate_secret_name(
                    f"{template.format(tenant_id='00000000-0000-4000-8000-000000000000')}-v1"
                )
            except (KeyError, IndexError, ValueError) as exc:
                raise ValueError(
                    f"{name} must format to a secret name; only {{tenant_id}} may be used"
                ) from exc
        pairs = {
            "naukri credential": (
                self.naukri_credential_version,
                self.naukri_next_credential_version,
            ),
            "linkedin credential": (
                self.linkedin_credential_version,
                self.linkedin_next_credential_version,
            ),
            "naukri webhook secret": (
                self.naukri_webhook_secret_version,
                self.naukri_next_webhook_secret_version,
            ),
            "linkedin webhook secret": (
                self.linkedin_webhook_secret_version,
                self.linkedin_next_webhook_secret_version,
            ),
        }
        for name, (current, following) in pairs.items():
            if following is not None and following == current:
                raise ValueError(f"the next {name} version must differ from the current one")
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
