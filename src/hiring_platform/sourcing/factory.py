"""Builds the partner adapters from settings.

With ``source_api_backend = "local"`` the adapters talk to Fake_Sources. With ``"injected"`` the
configured base URLs must be HTTPS and must not point at a loopback or ``.local`` host, which is
how Fake_Sources is kept out of staging and production (Requirement 11.6).
"""

from urllib.parse import urlsplit

import httpx

from hiring_platform.config import Settings
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.security.secrets import SecretProviderPort
from hiring_platform.sourcing.http import ProviderHttp, RetryPolicy
from hiring_platform.sourcing.linkedin import LinkedInAdapter
from hiring_platform.sourcing.naukri import NaukriAdapter
from hiring_platform.sourcing.ports import SourceProviderPort

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0", "fake-sources"})


class SourceConfigurationError(RuntimeError):
    pass


def validate_partner_url(url: str) -> None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https":
        raise SourceConfigurationError("partner base URLs must use https")
    if not host or host in _LOCAL_HOSTS or host.endswith(".local") or host.endswith(".localhost"):
        raise SourceConfigurationError("partner base URLs must not point at a local host")


def build_sources(
    settings: Settings, secrets: SecretProviderPort, client: httpx.AsyncClient
) -> dict[SourceProvider, SourceProviderPort]:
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
