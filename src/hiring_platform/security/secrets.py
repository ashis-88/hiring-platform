"""Secret retrieval port.

Configuration names secrets; it never holds their values. Provider API keys, webhook secrets and
the Outreach_Service credential are all fetched through :class:`SecretProviderPort` by name, so a
deployment swaps in a vault adapter without code changes.
"""

import os
import re
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from hiring_platform.domain.enums import PRODUCTION_LIKE_ENVIRONMENTS, Environment

_SECRET_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
ENV_PREFIX = "HIRING_PLATFORM_SECRET_"


class SecretNotFoundError(LookupError):
    """The named secret is not available. The message never contains a secret value."""


class SecretConfigurationError(RuntimeError):
    """A secret adapter was configured where it is not allowed."""


@dataclass(frozen=True, slots=True)
class SecretValue:
    """A secret whose ``repr`` and ``str`` never reveal the value."""

    _value: str

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "SecretValue(****)"

    __str__ = __repr__


@runtime_checkable
class SecretProviderPort(Protocol):
    def get(self, name: str) -> SecretValue: ...

    def probe(self) -> None: ...


def validate_secret_name(name: str) -> str:
    if not _SECRET_NAME.fullmatch(name):
        raise ValueError("secret names are lower-case letters, digits, '.', '_' or '-'")
    return name


def environment_variable_for(name: str) -> str:
    validate_secret_name(name)
    return ENV_PREFIX + re.sub(r"[.-]", "_", name).upper()


class EnvironmentSecretProvider:
    """Local adapter reading ``HIRING_PLATFORM_SECRET_<NAME>`` variables. Forbidden in staging and
    production, where secrets must come from a managed store."""

    def __init__(self, *, environment: Environment) -> None:
        if environment in PRODUCTION_LIKE_ENVIRONMENTS:
            raise SecretConfigurationError(
                "the environment secret provider is forbidden in this environment"
            )

    def get(self, name: str) -> SecretValue:
        variable = environment_variable_for(name)
        value = os.environ.get(variable)
        if not value:
            raise SecretNotFoundError(f"secret {name!r} is not configured ({variable})")
        return SecretValue(value)

    def probe(self) -> None:
        return None


def require_secret_provider(
    provider: SecretProviderPort | None, *, backend: str, environment: Environment
) -> SecretProviderPort:
    """Select the configured secret provider, failing closed."""

    if backend == "local":
        return EnvironmentSecretProvider(environment=environment)
    if provider is None:
        raise SecretConfigurationError("secret_provider_backend is 'injected' but none was given")
    if not isinstance(provider, SecretProviderPort):
        raise SecretConfigurationError("the injected secret provider does not match the port")
    return provider
