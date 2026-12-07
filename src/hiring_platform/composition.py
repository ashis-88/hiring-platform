"""Production runtime composition (V2 task 12.1, P5-REQ-073; docs/production-composition.md).

The API (``hiring_platform.main``) and the worker (``hiring-platform-worker``) build the same
object graph through :func:`build_container`:

1. :func:`composition_refusals` lists every offence against the production rules. In staging and
   production a ``local`` backend (local or fake adapter) or a telemetry exporter other than
   ``otlp`` refuses the start, and every offence is reported at once.
2. The managed adapters the settings select are constructed here: ``aws_secrets_manager``,
   ``s3``, ``aws_kms`` and ``novu``. An AWS module is imported only when its backend is selected,
   so a local run never loads boto3.
3. They are passed to :class:`~hiring_platform.container.ApplicationContainer` as injected
   adapters. An adapter passed to :func:`build_container` by the deployment wins over the managed
   one, which keeps ``injected`` available for every port.

:func:`compose_runtime` is what the entry points call: settings, JSON logging, the container and
telemetry, or exit status ``EX_CONFIG`` (78) with every refusal on stderr. Refusal messages name
settings and rules, never values.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, NoReturn

import httpx
from pydantic import ValidationError

from hiring_platform.config import Settings, get_settings
from hiring_platform.connectors.state import ConnectorStateConfigurationError
from hiring_platform.container import ApplicationContainer, ContainerConfigurationError
from hiring_platform.cv.storage import ObjectStoragePort
from hiring_platform.domain.enums import PRODUCTION_LIKE_ENVIRONMENTS
from hiring_platform.interviews.agent import InterviewAgentConfigurationError
from hiring_platform.observability.http import instrumented_client
from hiring_platform.observability.telemetry import (
    TelemetryConfigurationError,
    configure_telemetry,
)
from hiring_platform.protection.keys import KeyConfigurationError, KeyWrapperPort
from hiring_platform.security.redaction import configure_json_logging
from hiring_platform.security.secrets import (
    SecretConfigurationError,
    SecretProviderPort,
    require_secret_provider,
)
from hiring_platform.security.workload_identity import WorkloadIdentityConfigurationError
from hiring_platform.sourcing.factory import SourceConfigurationError
from hiring_platform.workers.notifier import OperatorNotifierPort

if TYPE_CHECKING:
    from hiring_platform.observability.telemetry import Runtime

EX_CONFIG = 78


class CompositionRefusedError(RuntimeError):
    """The composition is not allowed in this environment. ``offences`` name settings and rules."""

    def __init__(self, environment: str, offences: list[str]) -> None:
        self.offences = tuple(offences)
        lines = "\n".join(f"  - {offence}" for offence in offences)
        super().__init__(f"refusing to start with environment={environment}:\n{lines}")


# Every configuration error the composition can raise. Their messages name settings, never values.
CONFIGURATION_ERRORS: tuple[type[Exception], ...] = (
    ValidationError,
    CompositionRefusedError,
    ContainerConfigurationError,
    SecretConfigurationError,
    SourceConfigurationError,
    ConnectorStateConfigurationError,
    InterviewAgentConfigurationError,
    WorkloadIdentityConfigurationError,
    TelemetryConfigurationError,
    KeyConfigurationError,
)


def composition_refusals(settings: Settings) -> list[str]:
    """Every offence against the staging/production composition rules (empty elsewhere)."""

    if settings.environment not in PRODUCTION_LIKE_ENVIRONMENTS:
        return []
    offences = [
        f"HIRING_PLATFORM_{name.upper()}=local selects a local or fake adapter"
        for name in settings.local_backends()
    ]
    if settings.telemetry_exporter != "otlp":
        offences.append(
            f"HIRING_PLATFORM_TELEMETRY_EXPORTER={settings.telemetry_exporter}: "
            "staging and production export telemetry over otlp"
        )
    return offences


def declared_secret_names(settings: Settings) -> tuple[str, ...]:
    """Secret names this process always needs, probed by the managed secret provider's readiness
    check (metadata only). Per-tenant names (partner credentials, webhook secrets) are not known
    ahead of time and are not listed."""

    names: list[str] = []
    if settings.workload_auth_mode != "oauth2":
        names.extend([settings.outreach_token_secret, settings.outreach_downstream_token_secret])
        if settings.interview_agent_backend != "local":
            names.append(settings.interview_agent_api_key_secret)
    if settings.workload_auth_mode != "static":
        names.append(
            settings.workload_private_key_secret_name
            if settings.workload_client_auth_method == "private_key_jwt"
            else settings.workload_client_secret_name
        )
    if settings.operator_notifier_backend == "novu":
        names.append(settings.novu_api_key_secret)
    if settings.otlp_headers_secret is not None:
        names.append(settings.otlp_headers_secret)
    return tuple(dict.fromkeys(names))


def _aws_client(settings: Settings, service: str) -> Any:
    from hiring_platform.managed.aws.clients import aws_client

    assert settings.aws_region is not None  # enforced by Settings
    return aws_client(
        service, region=settings.aws_region, timeout_seconds=settings.aws_timeout_seconds
    )


def _secret_provider(settings: Settings) -> SecretProviderPort:
    if settings.secret_provider_backend == "aws_secrets_manager":
        from hiring_platform.managed.aws.secrets_manager import AwsSecretsManagerProvider

        return AwsSecretsManagerProvider(
            client=_aws_client(settings, "secretsmanager"),
            name_prefix=settings.secrets_manager_prefix,
            cache_ttl_seconds=settings.secrets_cache_ttl_seconds,
            max_stale_seconds=settings.secrets_max_stale_seconds,
            declared_names=declared_secret_names(settings),
        )
    return require_secret_provider(
        None, backend=settings.secret_provider_backend, environment=settings.environment
    )


def _object_storage(settings: Settings) -> ObjectStoragePort | None:
    if settings.object_storage_backend != "s3":
        return None
    from hiring_platform.managed.aws.s3_object_storage import S3ObjectStorage

    assert settings.s3_bucket is not None and settings.s3_kms_key_id is not None
    return S3ObjectStorage(
        client=_aws_client(settings, "s3"),
        bucket=settings.s3_bucket,
        kms_key_id=settings.s3_kms_key_id,
        key_prefix=settings.s3_key_prefix,
        expected_bucket_owner=settings.s3_expected_bucket_owner,
    )


def _key_wrapper(settings: Settings) -> KeyWrapperPort | None:
    if settings.key_wrapper_backend != "aws_kms":
        return None
    from hiring_platform.managed.aws.kms_key_wrapper import AwsKmsKeyWrapper

    assert settings.kms_key_id is not None  # enforced by Settings
    return AwsKmsKeyWrapper(
        client=_aws_client(settings, "kms"),
        key_id=settings.kms_key_id,
        previous_key_ids=settings.kms_previous_key_ids,
    )


def _operator_notifier(
    settings: Settings, secrets: SecretProviderPort, closers: list[Callable[[], Awaitable[None]]]
) -> OperatorNotifierPort | None:
    if settings.operator_notifier_backend != "novu":
        return None
    from hiring_platform.managed.novu import NovuOperatorNotifier

    assert settings.novu_operator_workflow_id is not None
    assert settings.novu_operator_topic_key is not None
    # Novu is a third party: traced and measured, but it receives no trace context.
    client = instrumented_client(
        timeout=httpx.Timeout(settings.novu_timeout_seconds), propagate=False
    )
    notifier = NovuOperatorNotifier(
        client=client,
        secrets=secrets,
        api_key_secret=settings.novu_api_key_secret,
        workflow_id=settings.novu_operator_workflow_id,
        topic_key=settings.novu_operator_topic_key,
        base_url=settings.novu_api_url,
    )
    closers.append(notifier.aclose)
    return notifier


def build_container(
    settings: Settings,
    *,
    secret_provider: SecretProviderPort | None = None,
    object_storage: ObjectStoragePort | None = None,
    operator_notifier: OperatorNotifierPort | None = None,
    key_wrapper: KeyWrapperPort | None = None,
    **container_kwargs: Any,
) -> ApplicationContainer:
    """The container with every selected managed adapter. Injected adapters win.

    Raises :class:`CompositionRefusedError` (staging/production rules, or an ``injected``
    backend without its adapter) or another member of :data:`CONFIGURATION_ERRORS`.
    """

    offences = composition_refusals(settings)
    if settings.key_wrapper_backend == "injected" and key_wrapper is None:
        offences.append(
            "HIRING_PLATFORM_KEY_WRAPPER_BACKEND=injected but no key wrapper was supplied"
        )
    if offences:
        raise CompositionRefusedError(settings.environment, offences)

    closers: list[Callable[[], Awaitable[None]]] = []
    secrets = secret_provider or _secret_provider(settings)
    return ApplicationContainer(
        settings=settings,
        secret_provider=secrets,
        object_storage=object_storage or _object_storage(settings),
        operator_notifier=operator_notifier or _operator_notifier(settings, secrets, closers),
        key_wrapper=key_wrapper or _key_wrapper(settings),
        owned_closers=closers,
        **container_kwargs,
    )


def refusal_message(exc: BaseException) -> str:
    """A one-line-per-offence description of a configuration error, safe for stderr."""

    if isinstance(exc, ValidationError):
        lines = []
        for error in exc.errors(include_input=False, include_url=False):
            location = ".".join(str(part) for part in error.get("loc", ())) or "settings"
            lines.append(f"  - {location}: {error.get('msg', 'invalid')}")
        return "invalid settings:\n" + "\n".join(lines)
    return str(exc)


def refuse(runtime: str, exc: BaseException) -> NoReturn:
    print(f"{runtime} configuration refused: {refusal_message(exc)}", file=sys.stderr)
    raise SystemExit(EX_CONFIG) from None


def compose_runtime(
    runtime: Runtime, *, settings: Settings | None = None, **overrides: Any
) -> ApplicationContainer:
    """Settings, JSON logging, the container and telemetry for one process, or exit 78.

    Telemetry is configured after the container so the OTLP exporter headers can be read through
    the composed secret provider; ``container.close()`` flushes and shuts it down.
    """

    try:
        active = settings or get_settings()
    except ValidationError as exc:
        refuse(runtime, exc)
    configure_json_logging(active.log_level)
    try:
        container = build_container(active, **overrides)
    except CONFIGURATION_ERRORS as exc:
        refuse(runtime, exc)
    try:
        container.telemetry = configure_telemetry(
            active, runtime=runtime, secrets=container.secrets
        )
    except CONFIGURATION_ERRORS as exc:
        refuse(runtime, exc)
    return container


__all__ = [
    "CONFIGURATION_ERRORS",
    "EX_CONFIG",
    "CompositionRefusedError",
    "build_container",
    "compose_runtime",
    "composition_refusals",
    "declared_secret_names",
    "refusal_message",
]
