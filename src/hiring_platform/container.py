"""Dependency container.

Builds every service once per process. In staging and production it refuses to start while any
backend is ``local``: a misconfigured deployment fails at boot, not on the first request that
needs a real adapter.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import httpx

from hiring_platform.applications.service import ApplicationService
from hiring_platform.candidates.service import CandidateService
from hiring_platform.config import Settings
from hiring_platform.connectors.health import ConnectorOperations
from hiring_platform.connectors.job_posts import JobPostSyncService
from hiring_platform.connectors.partner import PartnerConnector
from hiring_platform.connectors.ports import ConnectorDescriptor
from hiring_platform.connectors.reconciliation import Reconciler
from hiring_platform.connectors.selector import health_window, require_source_connectors
from hiring_platform.connectors.state import ConnectorStatePort, DatabaseConnectorState
from hiring_platform.connectors.webhooks import WebhookVerifierPort
from hiring_platform.cv.storage import LocalFilesystemObjectStorage, ObjectStoragePort
from hiring_platform.domain.enums import PRODUCTION_LIKE_ENVIRONMENTS, SourceProvider
from hiring_platform.forwarding.client import HttpOutreachClient, OutreachClientPort
from hiring_platform.forwarding.service import ForwardingService, queue_if_auto
from hiring_platform.interviews.agent import InterviewAgentPort, require_interview_agent
from hiring_platform.interviews.handoff_client import (
    HttpOutreachHandoffClient,
    OutreachHandoffPort,
)
from hiring_platform.interviews.service import InterviewService
from hiring_platform.jobs.service import JobService
from hiring_platform.operations.service import OperatorService
from hiring_platform.persistence.api_keys import DatabaseApiKeyStore
from hiring_platform.persistence.database import Database
from hiring_platform.privacy.service import PrivacyService
from hiring_platform.protection.keys import KeyWrapperPort, require_key_wrapper
from hiring_platform.protection.service import DataProtection
from hiring_platform.security.api_keys import ApiKeyAuthenticator, ApiKeyStorePort
from hiring_platform.security.secrets import SecretProviderPort, require_secret_provider
from hiring_platform.security.workload_credentials import (
    WorkloadComponents,
    build_workload_components,
)
from hiring_platform.sourcing.ports import SourceProviderPort
from hiring_platform.sourcing.queries import SourcingQueryService
from hiring_platform.workers.notifier import LogOperatorNotifier, OperatorNotifierPort

logger = logging.getLogger("hiring_platform.container")


class ContainerConfigurationError(RuntimeError):
    """The configuration is not allowed in this environment."""


@dataclass
class ApplicationContainer:
    settings: Settings
    database: Database | None = None
    secret_provider: SecretProviderPort | None = None
    api_key_store: ApiKeyStorePort | None = None
    source_adapters: dict[SourceProvider, SourceProviderPort] | None = None
    http_client: httpx.AsyncClient | None = None
    operator_notifier: OperatorNotifierPort | None = None
    object_storage: ObjectStoragePort | None = None
    outreach_client: OutreachClientPort | None = None
    interview_agent_adapter: InterviewAgentPort | None = None
    outreach_handoff_client: OutreachHandoffPort | None = None
    connector_state_adapter: ConnectorStatePort | None = None
    # V2 task 12: the managed KMS adapter that wraps tenant keys (``key_wrapper_backend=injected``).
    key_wrapper: KeyWrapperPort | None = None
    authenticator: ApiKeyAuthenticator = field(init=False)
    protection: DataProtection = field(init=False)
    privacy: PrivacyService = field(init=False)
    jobs: JobService = field(init=False)
    sources: dict[SourceProvider, SourceProviderPort] = field(init=False)
    applications: ApplicationService = field(init=False)
    candidates: CandidateService = field(init=False)
    notifier: OperatorNotifierPort = field(init=False)
    storage: ObjectStoragePort = field(init=False)
    sourcing_queries: SourcingQueryService = field(init=False)
    forwarding: ForwardingService = field(init=False)
    operations: OperatorService = field(init=False)
    outreach: OutreachClientPort = field(init=False)
    interview_agent: InterviewAgentPort = field(init=False)
    outreach_handoff: OutreachHandoffPort = field(init=False)
    interviews: InterviewService = field(init=False)
    workload: WorkloadComponents = field(init=False)
    connector_state: ConnectorStatePort = field(init=False)
    webhook_verifiers: dict[SourceProvider, WebhookVerifierPort] = field(init=False)
    connector_descriptors: dict[SourceProvider, ConnectorDescriptor] = field(init=False)
    connector_operations: ConnectorOperations = field(init=False)
    reconciler: Reconciler = field(init=False)
    job_posts: JobPostSyncService = field(init=False)
    _outreach_http: httpx.AsyncClient | None = field(init=False, default=None, repr=False)
    _agent_http: httpx.AsyncClient | None = field(init=False, default=None, repr=False)
    _handoff_http: httpx.AsyncClient | None = field(init=False, default=None, repr=False)

    def __post_init__(self) -> None:
        if self.settings.environment in PRODUCTION_LIKE_ENVIRONMENTS:
            local = self.settings.local_backends()
            if local:
                raise ContainerConfigurationError(
                    "local-only backends are forbidden in "
                    f"{self.settings.environment}: {', '.join(local)}"
                )
        self.database = self.database or Database(self.settings)
        self.secret_provider = require_secret_provider(
            self.secret_provider,
            backend=self.settings.secret_provider_backend,
            environment=self.settings.environment,
        )
        # Envelope encryption (V2 task 12): every tenant transaction of this database carries it.
        # A database that already has one (shared by tests and the e2e harness) keeps it unless a
        # key wrapper is injected explicitly.
        existing_protection = self.database.protection
        if self.key_wrapper is None and existing_protection is not None:
            self.protection = existing_protection
        else:
            self.protection = DataProtection(
                require_key_wrapper(
                    self.key_wrapper,
                    backend=self.settings.key_wrapper_backend,
                    environment=self.settings.environment,
                    secrets=self.secret_provider,
                    kek_secret=self.settings.data_kek_secret,
                )
            )
            self.database.protection = self.protection
        self.authenticator = ApiKeyAuthenticator(
            self.api_key_store or DatabaseApiKeyStore(self.database)
        )
        # Workload identity (V2 task 4.1): outbound credentials per audience and the inbound
        # token verifier. In ``oauth2`` mode no static cross-service key is ever read.
        self.workload = build_workload_components(self.settings, self.secret_provider)
        self.http_client = self.http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(self.settings.provider_timeout_seconds),
            follow_redirects=False,
        )
        # Provider connectors (V2 task 13): official partner connectors for ``injected``, the
        # Fake_Sources interim adapters for ``local``; fakes are refused in staging/production.
        self.connector_state = self.connector_state_adapter or DatabaseConnectorState(
            self.database, health_window=health_window(self.settings)
        )
        connectors = require_source_connectors(
            self.settings,
            self.secret_provider,
            self.http_client,
            state=self.connector_state,
            injected=self.source_adapters if self.source_adapters else None,
        )
        self.sources = connectors.sources
        self.webhook_verifiers = connectors.webhook_verifiers
        self.connector_descriptors = connectors.descriptors
        self.connector_operations = ConnectorOperations(
            self.database,
            self.settings,
            connectors.descriptors,
            {
                provider: adapter.contract.quota
                for provider, adapter in connectors.sources.items()
                if isinstance(adapter, PartnerConnector)
            },
        )
        self.reconciler = Reconciler(
            self.database,
            self.sources,
            interval=timedelta(minutes=self.settings.connector_reconciliation_interval_minutes),
            window=timedelta(hours=self.settings.connector_reconciliation_window_hours),
            edge=timedelta(minutes=self.settings.connector_reconciliation_edge_minutes),
            max_pages=self.settings.connector_reconciliation_max_pages,
        )
        self.job_posts = JobPostSyncService(self.database, self.sources)
        self.applications = ApplicationService(self.database, after_evaluation=[queue_if_auto])
        self.jobs = JobService(self.database, change_listeners=[self.applications.job_changed])
        self.candidates = CandidateService(
            self.database, on_candidate_changed=self.applications.candidate_changed
        )
        self.sourcing_queries = SourcingQueryService(self.database)
        self.forwarding = ForwardingService(self.database, self.applications)
        self.operations = OperatorService(self.database, self.forwarding)
        self.interviews = InterviewService(self.database)
        if self.outreach_client is not None:
            self.outreach = self.outreach_client
        else:
            if self.settings.environment in PRODUCTION_LIKE_ENVIRONMENTS and not (
                self.settings.outreach_base_url.startswith("https://")
            ):
                raise ContainerConfigurationError("outreach_base_url must use https")
            self._outreach_http = httpx.AsyncClient(
                timeout=httpx.Timeout(self.settings.outreach_timeout_seconds),
                follow_redirects=False,
            )
            self.outreach = HttpOutreachClient(
                self._outreach_http,
                base_url=self.settings.outreach_base_url,
                secrets=self.secret_provider,
                token_secret=self.settings.outreach_token_secret,
                credential=self.workload.outreach_intake,
            )
        if self.outreach_handoff_client is not None:
            self.outreach_handoff = self.outreach_handoff_client
        else:
            if self.settings.environment in PRODUCTION_LIKE_ENVIRONMENTS and not (
                self.settings.outreach_base_url.startswith("https://")
            ):
                raise ContainerConfigurationError("outreach_base_url must use https")
            self._handoff_http = httpx.AsyncClient(
                timeout=httpx.Timeout(self.settings.outreach_timeout_seconds),
                follow_redirects=False,
            )
            self.outreach_handoff = HttpOutreachHandoffClient(
                self._handoff_http,
                base_url=self.settings.outreach_base_url,
                secrets=self.secret_provider,
                token_secret=self.settings.outreach_downstream_token_secret,
                credential=self.workload.outreach_handoff,
            )
        selected_agent = require_interview_agent(
            self.interview_agent_adapter,
            settings=self.settings,
            secrets=self.secret_provider,
            credential=self.workload.interview_agent,
        )
        self.interview_agent = selected_agent.agent
        self._agent_http = selected_agent.owned_client
        if self.operator_notifier is not None:
            self.notifier = self.operator_notifier
        elif self.settings.operator_notifier_backend == "local":
            self.notifier = LogOperatorNotifier(environment=self.settings.environment)
        else:
            raise ContainerConfigurationError(
                "operator_notifier_backend is injected but none given"
            )
        if self.object_storage is not None:
            self.storage = self.object_storage
        elif self.settings.object_storage_backend == "local":
            self.storage = LocalFilesystemObjectStorage(
                Path(self.settings.object_storage_path), environment=self.settings.environment
            )
        else:
            raise ContainerConfigurationError("object_storage_backend is injected but none given")
        self.privacy = PrivacyService(self.database, self.storage)

    @property
    def db(self) -> Database:
        assert self.database is not None  # set in __post_init__
        return self.database

    @property
    def secrets(self) -> SecretProviderPort:
        assert self.secret_provider is not None  # set in __post_init__
        return self.secret_provider

    async def readiness_probe(self) -> dict[str, str]:
        """Check every dependency. Values are ``ok`` or a short failure label, never an error
        message, because the endpoint is unauthenticated."""

        checks: dict[str, str] = {}
        try:
            async with asyncio.timeout(self.settings.readiness_timeout_seconds):
                await self.db.probe()
            checks["database"] = "ok"
        except Exception as exc:  # noqa: BLE001 - every failure is reported as unavailable
            logger.warning(
                "readiness_database_failed", extra={"exception_type": type(exc).__name__}
            )
            checks["database"] = "unavailable"
        try:
            self.secrets.probe()
            checks["secret_provider"] = "ok"
        except Exception as exc:  # noqa: BLE001
            logger.warning("readiness_secrets_failed", extra={"exception_type": type(exc).__name__})
            checks["secret_provider"] = "unavailable"
        try:
            self.protection.probe()
            checks["data_protection"] = "ok"
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "readiness_data_protection_failed", extra={"exception_type": type(exc).__name__}
            )
            checks["data_protection"] = "unavailable"
        try:
            self.storage.probe()
            checks["object_storage"] = "ok"
        except Exception as exc:  # noqa: BLE001
            logger.warning("readiness_storage_failed", extra={"exception_type": type(exc).__name__})
            checks["object_storage"] = "unavailable"
        if self.workload.verifier is not None:
            try:
                async with asyncio.timeout(self.settings.readiness_timeout_seconds):
                    await self.workload.verifier.probe()
                checks["workload_identity"] = "ok"
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "readiness_workload_identity_failed",
                    extra={"exception_type": type(exc).__name__},
                )
                checks["workload_identity"] = "unavailable"
        return checks

    async def close(self) -> None:
        if self.http_client is not None:
            await self.http_client.aclose()
        if self._outreach_http is not None:
            await self._outreach_http.aclose()
        if self._agent_http is not None:
            await self._agent_http.aclose()
        if self._handoff_http is not None:
            await self._handoff_http.aclose()
        await self.workload.close()
        await self.db.dispose()
