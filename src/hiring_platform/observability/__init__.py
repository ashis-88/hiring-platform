"""OpenTelemetry tracing and metrics (V2 task 12.1, P5-REQ-006 criteria 3 and 4).

* ``telemetry`` owns the providers, the metric instruments and W3C trace-context propagation.
* ``http`` instruments inbound requests (an ASGI middleware) and outbound ``httpx`` calls (a
  transport wrapper).

Trace context crosses HTTP (``traceparent`` in and out), the outbox (stored with each command and
restored by the worker) and provider calls. Span and metric attributes are identifiers and closed
codes only: no URL paths with query strings, no request or response bodies, no exception messages,
no candidate data. Metric attributes are low-cardinality (no tenant or record ids).
"""
