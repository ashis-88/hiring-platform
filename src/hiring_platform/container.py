"""Dependency container.

Builds every service once per process. In staging and production it refuses to start while any
backend is ``local``: a misconfigured deployment fails at boot, not on the first request that
needs a real adapter.

The API and worker entry points build it through ``composition.build_container`` (V2 task 12.1),
which constructs the managed adapters the settings select and passes them in here as injected
adapters. Readiness (``readiness_report``) runs every non-mutating probe through
``readiness.ReadinessChecker``.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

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
from hiring_platform.observability.http import instrumented_client
from hiring_platform.observability.telemetry import TelemetryHandle
from hiring_platform.operations.service import OperatorService
from hiring_platform.persistence.api_keys import DatabaseApiKeyStore
from hiring_platform.persistence.database import Database
from hiring_platform.privacy.service import PrivacyService
from hiring_platform.protection.keys import KeyWrapperPort, require_key_wrapper
from hiring_platform.protection.service import DataProtection
from hiring_platform.readiness import ProbeTarget, ReadinessChecker, ReadinessReport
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


def backend_kind(backend: str) -> str:
    """``local``, ``injected`` or ``managed`` (a managed adapter shipped in this repository)."""

    return backend if backend in {"local", "injected"} else "managed"


def adapter_label(adapter: object) -> str:
    """An adapter's descriptor name: its ``adapter_name`` or, failing that, its class name."""

    name = getattr(adapter, "adapter_name", None)
    return name if isinstance(name, str) and name else type(adapter).__name__


async def _probe_sync(probe: Callable[[], None]) -> None:
    # Synchronous probes may block on a network round trip; keep them off the event loop.
    await asyncio.to_thread(probe)


def _adapter_check(adapter: Any) -> Callable[[], Awaitable[None]]:
    readiness_check = getattr(adapter, "readiness_check", None)
    if callable(readiness_check):
        return readiness_check  # type: ignore[no-any-return]
    return lambda: _probe_sync(adapter.probe)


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
    # The tenant-key wrapper (V2 task 12's ``KeyWrapperPort``): the managed ``aws-kms`` adapter
    # built by ``composition.build_container`` (V2 task 12.1) or an injected one. ``None`` selects
    # the local KEK (``key_wrapper_backend=local``) through ``require_key_wrapper``.
    key_wrapper: KeyWrapperPort | None = None
    # Release functions for resources the composition built for this container (managed adapters'
    # HTTP clients). Run by ``close``.
    owned_closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    # The process's telemetry, set by the entry point; listed in the composition and shut down
    # (flushed) by ``close``.
    telemetry: TelemetryHandle | None = None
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
    _readiness: ReadinessChecker | None = field(init=False, default=None, repr=False)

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
        # Partner APIs are third parties: traced and measured, but no trace context is sent.
        self.http_client = self.http_client or instrumented_client(
            timeout=httpx.Timeout(self.settings.provider_timeout_seconds), propagate=False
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
            self._outreach_http = instrumented_client(
                timeout=httpx.Timeout(self.settings.outreach_timeout_seconds)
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
            self._handoff_http = instrumented_client(
                timeout=httpx.Timeout(self.settings.outreach_timeout_seconds)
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
                f"operator_notifier_backend is {self.settings.operator_notifier_backend!r} but no "
                "notifier was given (build the container with composition.build_container)"
            )
        if self.object_storage is not None:
            self.storage = self.object_storage
        elif self.settings.object_storage_backend == "local":
            self.storage = LocalFilesystemObjectStorage(
                Path(self.settings.object_storage_path), environment=self.settings.environment
            )
        else:
            raise ContainerConfigurationError(
                f"object_storage_backend is {self.settings.object_storage_backend!r} but no "
                "object storage was given (build the container with composition.build_container)"
            )
        self.privacy = PrivacyService(self.database, self.storage)

    @property
    def db(self) -> Database:
        assert self.database is not None  # set in __post_init__
        return self.database

    @property
    def secrets(self) -> SecretProviderPort:
        assert self.secret_provider is not None  # set in __post_init__
        return self.secret_provider

    def composition(self) -> list[dict[str, str]]:
        """Each port's adapter as ``{port, kind, name}``. Names and kinds only, never settings
        values, so the list is safe on the unauthenticated readiness endpoint."""

        settings = self.settings
        entries = [
            {"port": "database", "kind": "managed", "name": "postgresql"},
            {
                "port": "secret_provider",
                "kind": backend_kind(settings.secret_provider_backend),
                "name": adapter_label(self.secrets),
            },
            {
                "port": "object_storage",
                "kind": backend_kind(settings.object_storage_backend),
                "name": adapter_label(self.storage),
            },
            {
                "port": "operator_notifier",
                "kind": backend_kind(settings.operator_notifier_backend),
                "name": adapter_label(self.notifier),
            },
        ]
        entries.append(
            {
                "port": "key_wrapper",
                "kind": backend_kind(settings.key_wrapper_backend),
                "name": self.protection.wrapper_name,
            }
        )
        entries.extend(
            [
                {
                    "port": "source_api",
                    "kind": backend_kind(settings.source_api_backend),
                    "name": ",".join(sorted(provider.value for provider in self.sources)),
                },
                {
                    "port": "interview_agent",
                    "kind": backend_kind(settings.interview_agent_backend),
                    "name": adapter_label(self.interview_agent),
                },
                {
                    "port": "workload_identity",
                    "kind": "local" if settings.workload_auth_mode == "static" else "managed",
                    "name": f"workload-{settings.workload_auth_mode}",
                },
            ]
        )
        if self.telemetry is not None:
            entries.append(self.telemetry.descriptor)
        return entries

    def readiness_targets(self) -> list[ProbeTarget]:
        """Every non-mutating capability probe. None sends, writes, enqueues or reads a secret
        value: the database probe reads ``alembic_version``, managed adapters use metadata calls
        (``DescribeSecret``, ``HeadBucket``, ``DescribeKey``, Novu ``GET /v1/integrations``) and
        the workload verifier fetches the public JWKS."""

        settings = self.settings
        targets = [
            ProbeTarget(
                capability="database.schema_revision",
                port="database",
                adapter="postgresql",
                kind="managed",
                check=self.db.probe,
            ),
            ProbeTarget(
                capability=getattr(self.secrets, "readiness_capability", "secret_provider.probe"),
                port="secret_provider",
                adapter=adapter_label(self.secrets),
                kind=backend_kind(settings.secret_provider_backend),
                check=_adapter_check(self.secrets),
            ),
            ProbeTarget(
                capability=getattr(self.storage, "readiness_capability", "object_storage.probe"),
                port="object_storage",
                adapter=adapter_label(self.storage),
                kind=backend_kind(settings.object_storage_backend),
                check=_adapter_check(self.storage),
            ),
        ]
        # V2 task 12's envelope encryption, probed through its key wrapper (the local KEK, an
        # injected wrapper or ``aws-kms`` ``DescribeKey``). No key is wrapped or unwrapped.
        protection = self.protection
        targets.append(
            ProbeTarget(
                capability=getattr(
                    self.key_wrapper, "readiness_capability", "data_protection.probe"
                ),
                port="data_protection",
                adapter=protection.wrapper_name,
                kind=backend_kind(settings.key_wrapper_backend),
                check=lambda: _probe_sync(protection.probe),
            )
        )
        if callable(getattr(self.notifier, "readiness_check", None)):
            targets.append(
                ProbeTarget(
                    capability=getattr(
                        self.notifier, "readiness_capability", "operator_notifier.probe"
                    ),
                    port="operator_notifier",
                    adapter=adapter_label(self.notifier),
                    kind=backend_kind(settings.operator_notifier_backend),
                    check=self.notifier.readiness_check,  # type: ignore[attr-defined]
                )
            )
        verifier = self.workload.verifier
        if verifier is not None:
            targets.append(
                ProbeTarget(
                    capability="workload_identity.jwks",
                    port="workload_identity",
                    adapter=f"workload-{settings.workload_auth_mode}",
                    kind="managed",
                    check=verifier.probe,
                )
            )
        return targets

    async def readiness_report(self) -> ReadinessReport:
        """Run (or reuse, for ``readiness_cache_seconds``) every readiness probe."""

        if self._readiness is None:
            self._readiness = ReadinessChecker(
                environment=self.settings.environment,
                targets=self.readiness_targets(),
                composition=self.composition(),
                timeout_seconds=self.settings.readiness_timeout_seconds,
                cache_seconds=self.settings.readiness_cache_seconds,
            )
        return await self._readiness.report()

    async def readiness_probe(self) -> dict[str, str]:
        """``{port: "ok" | "unavailable"}`` for ``/v1/health/ready``. Never an error message,
        because the endpoint is unauthenticated."""

        return (await self.readiness_report()).port_checks()

    async def close(self) -> None:
        if self.http_client is not None:
            await self.http_client.aclose()
        if self._outreach_http is not None:
            await self._outreach_http.aclose()
        if self._agent_http is not None:
            await self._agent_http.aclose()
        if self._handoff_http is not None:
            await self._handoff_http.aclose()
        for closer in reversed(self.owned_closers):
            try:
                await closer()
            except Exception as exc:  # noqa: BLE001 - closing must release everything else
                logger.warning(
                    "resource_close_failed", extra={"exception_type": type(exc).__name__}
                )
        await self.workload.close()
        await self.db.dispose()
        if self.telemetry is not None:
            # Flush the last spans and metrics after everything that records them has stopped.
            await asyncio.to_thread(self.telemetry.shutdown)
