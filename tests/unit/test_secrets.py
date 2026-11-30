import pytest

from hiring_platform.security.secrets import (
    EnvironmentSecretProvider,
    SecretNotFoundError,
    environment_variable_for,
)


def test_reads_named_secret_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HIRING_PLATFORM_SECRET_NAUKRI_WEBHOOK", "s3cret")
    value = EnvironmentSecretProvider(environment="local").get("naukri-webhook")
    assert value.reveal() == "s3cret"


def test_secret_value_never_prints() -> None:
    from hiring_platform.security.secrets import SecretValue

    value = SecretValue("s3cret")
    assert "s3cret" not in repr(value)
    assert "s3cret" not in str(value)
    assert "s3cret" not in f"{value}"


def test_missing_secret_names_variable_not_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HIRING_PLATFORM_SECRET_ABSENT", raising=False)
    with pytest.raises(SecretNotFoundError, match="HIRING_PLATFORM_SECRET_ABSENT"):
        EnvironmentSecretProvider(environment="local").get("absent")


@pytest.mark.parametrize("name", ["", "UPPER", "has space", "../etc", "a" * 129])
def test_rejects_invalid_secret_names(name: str) -> None:
    with pytest.raises(ValueError):
        environment_variable_for(name)
