"""Selects the source connectors and refuses fakes in staging and production (design §12.1;
AI HRMS ``docs/runtime-composition.md``, "The production refusal rule").

- ``source_api_backend = "local"``: the interim adapters that talk to Fake_Sources. Local and test
  only.
- ``source_api_backend = "injected"``: the official partner connectors, built from the configured
  contract files.

In staging and production every offence is collected before one
:class:`SourceConnectorRefusal` is raised, so a failed start lists every fix:

- a ``local`` source backend, or any connector whose descriptor is ``fake`` or missing;
- a partner base URL or OAuth2 token URL that is not HTTPS or points at a local host (which also
  keeps a Fake_Sources URL out);
- a contract file that is missing or invalid;
- in production, a contract that is not ``certified`` (staging may run uncertified contracts,
  because that is where certification happens).
"""

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import httpx

from hiring_platform.config import Settings
from hiring_platform.connectors.contract import ContractError, LoadedContract, load_contract
from hiring_platform.connectors.credentials import CredentialVersions, PartnerAuthenticator
from hiring_platform.connectors.linkedin import LinkedInPartnerConnector
from hiring_platform.connectors.naukri import NaukriPartnerConnector
from hiring_platform.connectors.partner import PartnerConnector
from hiring_platform.connectors.ports import ConnectorDescriptor, DescribedConnector
from hiring_platform.connectors.state import ConnectorStatePort
from hiring_platform.connectors.transport import PartnerTransport
from hiring_platform.connectors.webhooks import (
    InterimWebhookVerifier,
    PartnerWebhookVerifier,
    WebhookVerifierPort,
)
from hiring_platform.domain.enums import PRODUCTION_LIKE_ENVIRONMENTS, SourceProvider
from hiring_platform.security.secrets import SecretProviderPort
from hiring_platform.sourcing.factory import (
    SourceConfigurationError,
    build_sources,
    partner_url_problem,
)
from hiring_platform.sourcing.http import RetryPolicy
from hiring_platform.sourcing.ports import SourceProviderPort

_REPO_ROOT = Path(__file__).resolve().parents[3]


class SourceConnectorRefusal(SourceConfigurationError):
    """The source connector configuration is not allowed in this environment."""

    def __init__(self, environment: str, offences: list[str]) -> None:
        self.offences = tuple(offences)
        lines = "\n".join(f"  - {offence}" for offence in offences)
        super().__init__(
            f"refusing to start with environment={environment}; offending source connectors:\n"
            f"{lines}"
        )


@dataclass(frozen=True, slots=True)
class SourceConnectors:
    sources: dict[SourceProvider, SourceProviderPort]
    webhook_verifiers: dict[SourceProvider, WebhookVerifierPort]
    descriptors: dict[SourceProvider, ConnectorDescriptor]


@dataclass(frozen=True, slots=True)
class _ProviderSettings:
    base_url: str
    contract_path: str
    credential_template: str
    credentials: CredentialVersions
    webhook_template: str
    webhook_versions: CredentialVersions


def _provider_settings(settings: Settings, provider: SourceProvider) -> _ProviderSettings:
    if provider is SourceProvider.NAUKRI:
        return _ProviderSettings(
            base_url=settings.naukri_base_url,
            contract_path=settings.naukri_contract_path,
            credential_template=settings.naukri_credential_secret,
            credentials=CredentialVersions(
                settings.naukri_credential_version, settings.naukri_next_credential_version
            ),
            webhook_template=settings.naukri_webhook_secret,
            webhook_versions=CredentialVersions(
                settings.naukri_webhook_secret_version, settings.naukri_next_webhook_secret_version
            ),
        )
    return _ProviderSettings(
        base_url=settings.linkedin_base_url,
        contract_path=settings.linkedin_contract_path,
        credential_template=settings.linkedin_credential_secret,
        credentials=CredentialVersions(
            settings.linkedin_credential_version, settings.linkedin_next_credential_version
        ),
        webhook_template=settings.linkedin_webhook_secret,
        webhook_versions=CredentialVersions(
            settings.linkedin_webhook_secret_version,
            settings.linkedin_next_webhook_secret_version,
        ),
    )


def resolve_contract_path(path: str) -> Path:
    """A relative contract path is tried against the working directory, then the repository."""

    candidate = Path(path)
    if candidate.is_absolute() or candidate.exists():
        return candidate
    bundled = _REPO_ROOT / candidate
    return bundled if bundled.exists() else candidate


def load_provider_contract(settings: Settings, provider: SourceProvider) -> LoadedContract:
    config = _provider_settings(settings, provider)
    return load_contract(resolve_contract_path(config.contract_path), provider=provider)


def build_partner_connector(
    settings: Settings,
    provider: SourceProvider,
    *,
    loaded: LoadedContract,
    secrets: SecretProviderPort,
    client: httpx.AsyncClient,
    state: ConnectorStatePort,
) -> PartnerConnector:
    config = _provider_settings(settings, provider)
    authenticator = PartnerAuthenticator(
        provider=provider.value,
        spec=loaded.contract.auth,
        secrets=secrets,
        secret_template=config.credential_template,
        versions=config.credentials,
        client=client,
    )
    transport = PartnerTransport(
        provider=provider,
        contract=loaded.contract,
        base_url=config.base_url,
        client=client,
        auth=authenticator,
        state=state,
        policy=RetryPolicy(
            max_attempts=settings.provider_max_attempts,
            base_seconds=settings.provider_backoff_base_seconds,
            cap_seconds=settings.provider_backoff_cap_seconds,
        ),
        max_inline_retry_after_seconds=settings.connector_max_inline_retry_after_seconds,
    )
    if provider is SourceProvider.NAUKRI:
        return NaukriPartnerConnector(loaded=loaded, transport=transport)
    return LinkedInPartnerConnector(loaded=loaded, transport=transport)


def require_source_connectors(
    settings: Settings,
    secrets: SecretProviderPort,
    client: httpx.AsyncClient,
    *,
    state: ConnectorStatePort,
    injected: dict[SourceProvider, SourceProviderPort] | None = None,
) -> SourceConnectors:
    environment = settings.environment
    production_like = environment in PRODUCTION_LIKE_ENVIRONMENTS
    offences: list[str] = []
    sources: dict[SourceProvider, SourceProviderPort] = {}

    if injected is not None:
        sources = dict(injected)
    elif settings.source_api_backend == "local":
        if production_like:
            offences.append(
                "source_api_backend=local selects the Fake_Sources interim adapters; "
                "set it to injected"
            )
        else:
            sources = build_sources(settings, secrets, client)
    else:
        for provider in SourceProvider:
            config = _provider_settings(settings, provider)
            if production_like and (problem := partner_url_problem(config.base_url)):
                offences.append(f"{provider.value} base URL: {problem}")
            try:
                loaded = load_provider_contract(settings, provider)
            except ContractError as exc:
                offences.append(f"{provider.value} contract: {exc}")
                continue
            token_url = loaded.contract.auth.token_url
            if production_like and token_url and (problem := partner_url_problem(token_url)):
                offences.append(f"{provider.value} OAuth2 token URL: {problem}")
            if environment == "production" and not loaded.certified:
                offences.append(
                    f"{provider.value} contract {loaded.contract.contract_id} "
                    f"{loaded.contract.version} is {loaded.contract.certification.status}; "
                    "production needs a certified partner contract"
                )
            try:
                sources[provider] = build_partner_connector(
                    settings, provider, loaded=loaded, secrets=secrets, client=client, state=state
                )
            except ValueError as exc:
                offences.append(f"{provider.value} connector: {exc}")

    descriptors: dict[SourceProvider, ConnectorDescriptor] = {}
    for provider, adapter in sources.items():
        if isinstance(adapter, DescribedConnector):
            descriptors[provider] = adapter.descriptor
            if production_like and adapter.descriptor.kind != "partner":
                offences.append(
                    f"{provider.value}: {adapter.descriptor.name} is a {adapter.descriptor.kind} "
                    "connector; fakes are forbidden outside local and test"
                )
        elif production_like:
            offences.append(f"{provider.value}: the injected connector declares no descriptor")
    if production_like:
        missing = [p.value for p in SourceProvider if p not in sources]
        if missing and not offences:
            offences.append(f"no connector for: {', '.join(missing)}")
    if offences:
        raise SourceConnectorRefusal(environment, offences)

    verifiers: dict[SourceProvider, WebhookVerifierPort] = {}
    tolerance = settings.webhook_timestamp_tolerance_seconds
    for provider, adapter in sources.items():
        if isinstance(adapter, PartnerConnector):
            if adapter.contract.webhook is not None:
                config = _provider_settings(settings, provider)
                verifiers[provider] = PartnerWebhookVerifier(
                    provider=provider,
                    spec=adapter.contract.webhook,
                    secrets=secrets,
                    secret_template=config.webhook_template,
                    versions=config.webhook_versions,
                    tolerance_seconds=tolerance,
                )
        elif not production_like:
            verifiers[provider] = InterimWebhookVerifier(
                provider=provider, secrets=secrets, tolerance_seconds=tolerance
            )
    return SourceConnectors(sources=sources, webhook_verifiers=verifiers, descriptors=descriptors)


def health_window(settings: Settings) -> timedelta:
    return timedelta(minutes=settings.connector_health_window_minutes)
