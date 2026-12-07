"""Telemetry providers, metric instruments and trace-context propagation.

Instrumented code asks this module for its tracer (:func:`tracer`) and instruments
(:func:`instruments`) at the moment of use. Until :func:`configure_telemetry` (or a test's
:func:`install`) runs they come from the global OpenTelemetry API, which is a no-op, so importing
or running any module never requires the SDK.

:func:`configure_telemetry` is called once per process by the API and worker entry points:

* ``none`` installs nothing: the API stays a no-op;
* ``console`` writes spans and metrics to stdout (local debugging; refused in staging and
  production by the composition rule);
* ``otlp`` exports both over OTLP/HTTP to ``otlp_endpoint`` (``/v1/traces``, ``/v1/metrics``),
  with optional exporter headers read once from the secret ``otlp_headers_secret`` (JSON object).

Sampling is parent-based with ``trace_sample_ratio`` for new traces, so a caller's sampling
decision is honoured across services.

Only the W3C ``traceparent``/``tracestate`` headers are propagated. Baggage is deliberately not
propagated: it is free-form and could carry personal data across a trust boundary.
"""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from opentelemetry import metrics, trace
from opentelemetry.context import Context
from opentelemetry.metrics import Counter, Histogram, Meter, MeterProvider
from opentelemetry.trace import Tracer, TracerProvider
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from hiring_platform import __version__

if TYPE_CHECKING:
    from hiring_platform.config import Settings
    from hiring_platform.security.secrets import SecretProviderPort

INSTRUMENTATION_SCOPE = "hiring_platform"
TRACE_CONTEXT_KEYS = frozenset({"traceparent", "tracestate"})
MAX_TRACE_CONTEXT_VALUE = 512

Runtime = Literal["api", "worker"]

_PROPAGATOR = TraceContextTextMapPropagator()

# Explicit bucket boundaries (seconds) shared by every duration histogram: from a fast database
# round trip to a long provider call that is close to the worker lease.
DURATION_BUCKETS_SECONDS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
)
# Queue age spans seconds to days (a command stuck behind an expired lease).
QUEUE_AGE_BUCKETS_SECONDS: tuple[float, ...] = (
    1.0,
    5.0,
    15.0,
    30.0,
    60.0,
    300.0,
    900.0,
    1800.0,
    3600.0,
    21600.0,
    86400.0,
)


class TelemetryConfigurationError(RuntimeError):
    """Telemetry export is misconfigured. The message names settings, never values."""


@dataclass(frozen=True, slots=True)
class Instruments:
    """Every metric this service records. Attribute sets are documented in
    ``docs/production-composition.md`` and are all low-cardinality."""

    http_server_duration: Histogram
    http_client_duration: Histogram
    outbox_commands: Counter
    outbox_command_duration: Histogram
    outbox_queue_age: Histogram
    worker_tick_duration: Histogram
    worker_job_duration: Histogram
    operator_notifications: Counter
    readiness_probe_duration: Histogram

    @classmethod
    def create(cls, meter: Meter) -> Instruments:
        def duration(name: str, description: str) -> Histogram:
            return _histogram(meter, name, "s", description, DURATION_BUCKETS_SECONDS)

        return cls(
            http_server_duration=duration(
                "http.server.request.duration", "Duration of inbound HTTP requests."
            ),
            http_client_duration=duration(
                "http.client.request.duration", "Duration of outbound HTTP requests."
            ),
            outbox_commands=meter.create_counter(
                "hiring_platform.outbox.commands",
                unit="{command}",
                description="Outbox commands handled, by command type and outcome.",
            ),
            outbox_command_duration=duration(
                "hiring_platform.outbox.command.duration", "Time spent handling one command."
            ),
            outbox_queue_age=_histogram(
                meter,
                "hiring_platform.outbox.queue_age",
                "s",
                "Time from a command becoming due to a worker claiming it.",
                QUEUE_AGE_BUCKETS_SECONDS,
            ),
            worker_tick_duration=duration(
                "hiring_platform.worker.tick.duration", "Duration of one worker tick."
            ),
            worker_job_duration=duration(
                "hiring_platform.worker.job.duration", "Duration of one periodic worker job."
            ),
            operator_notifications=meter.create_counter(
                "hiring_platform.operator_notifications",
                unit="{notification}",
                description="Operator notifications handed to the notifier, by category/outcome.",
            ),
            readiness_probe_duration=duration(
                "hiring_platform.readiness.probe.duration", "Duration of one readiness probe."
            ),
        )


def _histogram(
    meter: Meter, name: str, unit: str, description: str, buckets: tuple[float, ...]
) -> Histogram:
    return meter.create_histogram(
        name,
        unit=unit,
        description=description,
        explicit_bucket_boundaries_advisory=list(buckets),
    )


@dataclass
class _State:
    tracer_provider: TracerProvider | None = None
    meter_provider: MeterProvider | None = None
    instruments: Instruments | None = None
    instruments_for: object | None = None


_state = _State()


def tracer() -> Tracer:
    provider = _state.tracer_provider or trace.get_tracer_provider()
    return provider.get_tracer(INSTRUMENTATION_SCOPE, __version__)


def instruments() -> Instruments:
    provider = _state.meter_provider or metrics.get_meter_provider()
    if _state.instruments is None or _state.instruments_for is not provider:
        _state.instruments = Instruments.create(
            provider.get_meter(INSTRUMENTATION_SCOPE, __version__)
        )
        _state.instruments_for = provider
    return _state.instruments


def install(
    *, tracer_provider: TracerProvider | None, meter_provider: MeterProvider | None
) -> None:
    """Use these providers for every span and metric this service records from now on.

    ``None`` falls back to the global OpenTelemetry provider. Tests install SDK providers with
    in-memory exporters here, which avoids the process-wide, set-once global providers.
    """

    _state.tracer_provider = tracer_provider
    _state.meter_provider = meter_provider
    _state.instruments = None
    _state.instruments_for = None


def inject_trace_context(context: Context | None = None) -> dict[str, str]:
    """The W3C trace context of ``context`` (default: the current one); empty when not traced."""

    carrier: dict[str, str] = {}
    _PROPAGATOR.inject(carrier, context=context)
    return {key: value for key, value in carrier.items() if key in TRACE_CONTEXT_KEYS}


def extract_trace_context(carrier: Mapping[str, Any] | None) -> Context:
    """A context whose parent is the span in ``carrier``. Anything malformed is ignored."""

    if not carrier:
        return Context()
    clean = {
        str(key).lower(): value
        for key, value in carrier.items()
        if str(key).lower() in TRACE_CONTEXT_KEYS
        and isinstance(value, str)
        and len(value) <= MAX_TRACE_CONTEXT_VALUE
    }
    return _PROPAGATOR.extract(clean, context=Context())


def current_trace_ids() -> tuple[str, str] | None:
    """``(trace_id, span_id)`` of the current span as hex, for log correlation."""

    span_context = trace.get_current_span().get_span_context()
    if not span_context.is_valid:
        return None
    return format(span_context.trace_id, "032x"), format(span_context.span_id, "016x")


@dataclass
class TelemetryHandle:
    """What :func:`configure_telemetry` installed; ``shutdown`` flushes and stops exporters."""

    exporter: str
    tracer_provider: Any | None = None
    meter_provider: Any | None = None

    @property
    def descriptor(self) -> dict[str, str]:
        kind = {"otlp": "managed", "console": "local", "none": "none"}[self.exporter]
        name = {"otlp": "otlp-http", "console": "console", "none": "none"}[self.exporter]
        return {"port": "telemetry", "kind": kind, "name": name}

    def shutdown(self) -> None:
        if self.tracer_provider is not None:
            self.tracer_provider.shutdown()
        if self.meter_provider is not None:
            self.meter_provider.shutdown()


def configure_telemetry(
    settings: Settings, *, runtime: Runtime, secrets: SecretProviderPort | None = None
) -> TelemetryHandle:
    """Install the SDK providers and exporters ``settings`` select. Call once per process."""

    if settings.telemetry_exporter == "none":
        return TelemetryHandle(exporter="none")

    from opentelemetry.sdk.metrics import MeterProvider as SdkMeterProvider
    from opentelemetry.sdk.metrics.export import (
        ConsoleMetricExporter,
        MetricExporter,
        PeriodicExportingMetricReader,
    )
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider as SdkTracerProvider
    from opentelemetry.sdk.trace.export import (
        BatchSpanProcessor,
        ConsoleSpanExporter,
        SpanExporter,
    )
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

    resource = Resource.create(
        {
            "service.name": settings.app_name,
            "service.version": settings.app_version,
            "service.instance.id": f"{socket.gethostname()}:{os.getpid()}",
            "deployment.environment.name": settings.environment,
            "hiring_platform.runtime": runtime,
        }
    )
    span_exporter: SpanExporter
    metric_exporter: MetricExporter
    if settings.telemetry_exporter == "otlp":
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        assert settings.otlp_endpoint is not None  # enforced by Settings
        base = settings.otlp_endpoint.rstrip("/")
        headers = _exporter_headers(settings, secrets)
        span_exporter = OTLPSpanExporter(
            endpoint=f"{base}/v1/traces",
            headers=headers,
            timeout=max(1, int(settings.otlp_timeout_seconds)),
        )
        metric_exporter = OTLPMetricExporter(
            endpoint=f"{base}/v1/metrics",
            headers=headers,
            timeout=max(1, int(settings.otlp_timeout_seconds)),
        )
    else:
        span_exporter = ConsoleSpanExporter()
        metric_exporter = ConsoleMetricExporter()

    tracer_provider = SdkTracerProvider(
        resource=resource, sampler=ParentBased(TraceIdRatioBased(settings.trace_sample_ratio))
    )
    tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter))
    reader = PeriodicExportingMetricReader(
        metric_exporter,
        export_interval_millis=settings.metrics_export_interval_seconds * 1000,
        export_timeout_millis=settings.otlp_timeout_seconds * 1000,
    )
    meter_provider = SdkMeterProvider(resource=resource, metric_readers=[reader])
    # Global as well, so third-party code using the API joins the same traces.
    trace.set_tracer_provider(tracer_provider)
    metrics.set_meter_provider(meter_provider)
    install(tracer_provider=tracer_provider, meter_provider=meter_provider)
    return TelemetryHandle(
        exporter=settings.telemetry_exporter,
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
    )


def _exporter_headers(
    settings: Settings, secrets: SecretProviderPort | None
) -> dict[str, str] | None:
    if settings.otlp_headers_secret is None:
        return None
    if secrets is None:
        raise TelemetryConfigurationError("otlp_headers_secret needs a secret provider")
    from hiring_platform.security.secrets import SecretNotFoundError

    try:
        raw = secrets.get(settings.otlp_headers_secret).reveal()
    except SecretNotFoundError as exc:
        raise TelemetryConfigurationError("the otlp_headers_secret secret is missing") from exc
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise TelemetryConfigurationError("otlp_headers_secret must hold a JSON object") from exc
    if not isinstance(parsed, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in parsed.items()
    ):
        raise TelemetryConfigurationError("otlp_headers_secret must map header names to strings")
    return {key.lower(): value for key, value in parsed.items()}
