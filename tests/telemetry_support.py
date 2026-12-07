"""In-memory OpenTelemetry providers for tests (V2 task 12.1).

``hiring_platform.observability.telemetry.install`` swaps the providers the service records with,
so tests never touch the process-wide, set-once global providers.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from hiring_platform.observability import telemetry


@dataclass
class Recorded:
    tracer_provider: TracerProvider
    spans: InMemorySpanExporter
    metrics: InMemoryMetricReader

    def finished(self, name: str | None = None) -> list[ReadableSpan]:
        spans = list(self.spans.get_finished_spans())
        return [span for span in spans if name is None or span.name == name]

    def points(self, metric_name: str) -> list[Any]:
        data = self.metrics.get_metrics_data()
        found: list[Any] = []
        if data is None:
            return found
        for resource_metrics in data.resource_metrics:
            for scope_metrics in resource_metrics.scope_metrics:
                for metric in scope_metrics.metrics:
                    if metric.name == metric_name:
                        found.extend(metric.data.data_points)
        return found


@pytest.fixture
def recorded() -> Iterator[Recorded]:
    spans = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader])
    telemetry.install(tracer_provider=tracer_provider, meter_provider=meter_provider)
    try:
        yield Recorded(tracer_provider=tracer_provider, spans=spans, metrics=reader)
    finally:
        telemetry.install(tracer_provider=None, meter_provider=None)
        tracer_provider.shutdown()
        meter_provider.shutdown()
