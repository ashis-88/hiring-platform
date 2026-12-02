"""Builds the interim (Fake_Sources) partner adapters. Local and test only.

The service composes its sources through
:func:`hiring_platform.connectors.selector.require_source_connectors`, which builds the official
partner connectors for ``source_api_backend = "injected"`` and refuses Fake_Sources in staging and
production. This builder remains for local runs and the test suite. It refuses staging and
production outright, and for ``injected`` it still applies the partner URL rule (HTTPS, not a
loopback or ``.local`` host), which keeps a Fake_Sources URL out (Requirement 11.6).
"""

from urllib.parse import urlsplit

import httpx

from hiring_platform.config import Settings
from hiring_platform.domain.enums import PRODUCTION_LIKE_ENVIRONMENTS, SourceProvider
from hiring_platform.security.secrets import SecretProviderPort
from hiring_platform.sourcing.http import ProviderHttp, RetryPolicy
from hiring_platform.sourcing.linkedin import LinkedInAdapter
from hiring_platform.sourcing.naukri import NaukriAdapter
from hiring_platform.sourcing.ports import SourceProviderPort

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0", "fake-sources"})


class SourceConfigurationError(RuntimeError):
    pass


def partner_url_problem(url: str) -> str | None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https":
        return "partner URLs must use https"
    if not host or host in _LOCAL_HOSTS or host.endswith(".local") or host.endswith(".localhost"):
        return "partner URLs must not point at a local host (Fake_Sources)"
    return None


def validate_partner_url(url: str) -> None:
    problem = partner_url_problem(url)
    if problem is not None:
        raise SourceConfigurationError(problem)


def build_sources(
    settings: Settings, secrets: SecretProviderPort, client: httpx.AsyncClient
) -> dict[SourceProvider, SourceProviderPort]:
    if settings.environment in PRODUCTION_LIKE_ENVIRONMENTS:
        raise SourceConfigurationError(
            "the Fake_Sources interim adapters are forbidden in staging and production"
        )
    if settings.source_api_backend == "injected":
        validate_partner_url(settings.naukri_base_url)
        validate_partner_url(settings.linkedin_base_url)
    policy = RetryPolicy(
        max_attempts=settings.provider_max_attempts,
        base_seconds=settings.provider_backoff_base_seconds,
        cap_seconds=settings.provider_backoff_cap_seconds,
    )
    return {
        SourceProvider.NAUKRI: NaukriAdapter(
            ProviderHttp(client, SourceProvider.NAUKRI.value, policy),
            base_url=settings.naukri_base_url,
            secrets=secrets,
            api_key_secret=settings.naukri_api_key_secret,
        ),
        SourceProvider.LINKEDIN: LinkedInAdapter(
            ProviderHttp(client, SourceProvider.LINKEDIN.value, policy),
            base_url=settings.linkedin_base_url,
            secrets=secrets,
            api_token_secret=settings.linkedin_api_token_secret,
        ),
    }
