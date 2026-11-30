import pytest
from pydantic import ValidationError

from hiring_platform.config import Settings
from hiring_platform.container import ApplicationContainer, ContainerConfigurationError
from hiring_platform.security.secrets import (
    EnvironmentSecretProvider,
    SecretConfigurationError,
    SecretValue,
)


class StubSecrets:
    def get(self, name: str) -> SecretValue:
        return SecretValue("x")

    def probe(self) -> None:
        return None


def test_defaults_are_local() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.environment == "local"
    assert settings.local_backends() == ("secret_provider_backend",)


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
    )
    container = ApplicationContainer(settings=settings, secret_provider=StubSecrets())
    assert isinstance(container.secrets, StubSecrets)


def test_injected_backend_without_adapter_fails_closed() -> None:
    settings = Settings(_env_file=None, secret_provider_backend="injected")  # type: ignore[call-arg]
    with pytest.raises(SecretConfigurationError):
        ApplicationContainer(settings=settings)


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_environment_secret_provider_is_forbidden_directly(environment: str) -> None:
    with pytest.raises(SecretConfigurationError):
        EnvironmentSecretProvider(environment=environment)  # type: ignore[arg-type]
