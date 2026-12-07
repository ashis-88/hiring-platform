import pytest
from pydantic import ValidationError

from hiring_platform.config import Settings
from hiring_platform.container import ApplicationContainer, ContainerConfigurationError
from hiring_platform.cv.storage import InMemoryObjectStorage
from hiring_platform.protection.keys import WrapContext
from hiring_platform.security.secrets import (
    EnvironmentSecretProvider,
    SecretConfigurationError,
    SecretValue,
)
from hiring_platform.sourcing.factory import SourceConfigurationError


class StubNotifier:
    async def notify(self, tenant_id: object, category: str, details: object) -> None:
        return None


class StubSecrets:
    def get(self, name: str) -> SecretValue:
        return SecretValue("x")

    def probe(self) -> None:
        return None


class StubKeyWrapper:
    """Stands in for a managed KMS key wrapper; never asked to wrap in these tests."""

    name = "stub-kms"

    async def wrap(self, plaintext: bytes, context: WrapContext) -> bytes:
        raise AssertionError("not used")

    async def unwrap(self, wrapped: bytes, context: WrapContext) -> bytes:
        raise AssertionError("not used")

    def probe(self) -> None:
        return None


def test_defaults_are_local() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.environment == "local"
    assert settings.local_backends() == (
        "secret_provider_backend",
        "operator_notifier_backend",
        "object_storage_backend",
        "source_api_backend",
        "interview_agent_backend",
        "key_wrapper_backend",
    )


def test_database_url_requires_psycopg_driver() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url="postgresql://u:p@localhost/db")  # type: ignore[call-arg]


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_container_refuses_local_backends_in_production_like_environments(
    environment: str,
) -> None:
    settings = Settings(_env_file=None, environment=environment)  # type: ignore[call-arg]
    with pytest.raises(ContainerConfigurationError, match="secret_provider_backend"):
        ApplicationContainer(settings=settings)


def test_container_accepts_injected_backends_in_production() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="production",
        secret_provider_backend="injected",
        operator_notifier_backend="injected",
        object_storage_backend="injected",
        source_api_backend="injected",
        naukri_base_url="https://partner.naukri.example/v1",
        linkedin_base_url="https://api.linkedin.example/v2",
        outreach_base_url="https://outreach.example/v1",
        interview_agent_backend="injected",
        interview_agent_base_url="https://interview-agent.example",
        key_wrapper_backend="injected",
    )
    container = ApplicationContainer(
        settings=settings,
        secret_provider=StubSecrets(),
        operator_notifier=StubNotifier(),
        object_storage=InMemoryObjectStorage(),
        key_wrapper=StubKeyWrapper(),
    )
    assert isinstance(container.secrets, StubSecrets)


@pytest.mark.parametrize(
    "url",
    [
        "http://partner.naukri.example/v1",
        "https://127.0.0.1:8300/naukri/v1",
        "https://localhost/naukri/v1",
        "https://fake-sources/naukri/v1",
        "https://fake.naukri.local/v1",
    ],
)
def test_injected_sources_refuse_fake_or_insecure_urls(url: str) -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="production",
        secret_provider_backend="injected",
        operator_notifier_backend="injected",
        object_storage_backend="injected",
        source_api_backend="injected",
        naukri_base_url=url,
        linkedin_base_url="https://api.linkedin.example/v2",
        outreach_base_url="https://outreach.example/v1",
        interview_agent_backend="injected",
        interview_agent_base_url="https://interview-agent.example",
        key_wrapper_backend="injected",
    )
    with pytest.raises(SourceConfigurationError):
        ApplicationContainer(
            settings=settings,
            secret_provider=StubSecrets(),
            operator_notifier=StubNotifier(),
            object_storage=InMemoryObjectStorage(),
            key_wrapper=StubKeyWrapper(),
        )


def test_injected_backend_without_adapter_fails_closed() -> None:
    settings = Settings(_env_file=None, secret_provider_backend="injected")  # type: ignore[call-arg]
    with pytest.raises(SecretConfigurationError):
        ApplicationContainer(settings=settings)


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_environment_secret_provider_is_forbidden_directly(environment: str) -> None:
    with pytest.raises(SecretConfigurationError):
        EnvironmentSecretProvider(environment=environment)  # type: ignore[arg-type]


def test_production_requires_https_outreach() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="production",
        secret_provider_backend="injected",
        operator_notifier_backend="injected",
        object_storage_backend="injected",
        source_api_backend="injected",
        naukri_base_url="https://partner.naukri.example/v1",
        linkedin_base_url="https://api.linkedin.example/v2",
        outreach_base_url="http://outreach.example/v1",
        interview_agent_backend="injected",
        interview_agent_base_url="https://interview-agent.example",
        key_wrapper_backend="injected",
    )
    with pytest.raises(ContainerConfigurationError, match="https"):
        ApplicationContainer(
            settings=settings,
            secret_provider=StubSecrets(),
            operator_notifier=StubNotifier(),
            object_storage=InMemoryObjectStorage(),
            key_wrapper=StubKeyWrapper(),
        )
