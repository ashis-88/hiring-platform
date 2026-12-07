"""HTTP tracing and metrics: an ASGI middleware for inbound requests and an ``httpx`` transport
wrapper for outbound calls.

Attributes follow the OpenTelemetry HTTP semantic conventions, restricted to what is safe here:

* server spans and ``http.server.request.duration`` carry the method, the route *template*
  (``/v1/candidates/{candidate_id}``, never the concrete path or query) and the status code;
* client spans and ``http.client.request.duration`` carry the method, ``server.address``,
  ``server.port`` and the status code. The URL path and query are not recorded, because partner
  paths contain profile ids and search terms;
* failures record ``error.type`` (the status code or the exception class). Exception messages and
  stack traces are never recorded: they can quote candidate data.

Probe routes (``/health/*``, ``/ready``) are measured but not traced, so load-balancer probes do
not flood the trace store.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from hiring_platform.observability.telemetry import (
    extract_trace_context,
    inject_trace_context,
    instruments,
    tracer,
)

KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
PROBE_PATH_SUFFIXES = ("/health/live", "/health/ready")
PROBE_PATHS = frozenset({"/ready"})


def _method(raw: str) -> str:
    method = raw.upper()
    return method if method in KNOWN_METHODS else "_OTHER"


def _route_template(scope: Scope) -> str | None:
    route = scope.get("route")
    template = getattr(route, "path_format", None) or getattr(route, "path", None)
    return template if isinstance(template, str) else None


def _is_probe(path: str) -> bool:
    return path in PROBE_PATHS or path.endswith(PROBE_PATH_SUFFIXES)


class TelemetryMiddleware:
    """One SERVER span per request, parented on an inbound ``traceparent``, and the server
    request-duration metric. Install inside ``CorrelationIdMiddleware`` so the span carries the
    request's correlation id."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = _method(str(scope.get("method", "GET")))
        status: dict[str, int] = {}

        async def send_with_status(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = int(message["status"])
            await send(message)

        started = time.perf_counter()
        if _is_probe(str(scope.get("path", ""))):
            error: str | None = None
            try:
                await self.app(scope, receive, send_with_status)
            except Exception as exc:
                error = type(exc).__qualname__
                raise
            finally:
                self._record(scope, method, status.get("code"), error, started)
            return

        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
            if key.lower() in (b"traceparent", b"tracestate")
        }
        with tracer().start_as_current_span(
            method,
            context=extract_trace_context(headers),
            kind=SpanKind.SERVER,
            attributes={"http.request.method": method, "url.scheme": str(scope.get("scheme"))},
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            error = None
            try:
                await self.app(scope, receive, send_with_status)
            except Exception as exc:
                error = type(exc).__qualname__
                raise
            finally:
                route = self._record(scope, method, status.get("code"), error, started)
                self._finish_span(span, scope, method, route, status.get("code"), error)

    @staticmethod
    def _record(
        scope: Scope, method: str, code: int | None, error: str | None, started: float
    ) -> str | None:
        route = _route_template(scope)
        attributes: dict[str, Any] = {"http.request.method": method}
        if route is not None:
            attributes["http.route"] = route
        if code is not None:
            attributes["http.response.status_code"] = code
        if error is not None:
            attributes["error.type"] = error
        elif code is not None and code >= 500:
            attributes["error.type"] = str(code)
        instruments().http_server_duration.record(time.perf_counter() - started, attributes)
        return route

    @staticmethod
    def _finish_span(
        span: Span,
        scope: Scope,
        method: str,
        route: str | None,
        code: int | None,
        error: str | None,
    ) -> None:
        if route is not None:
            span.update_name(f"{method} {route}")
            span.set_attribute("http.route", route)
        if code is not None:
            span.set_attribute("http.response.status_code", code)
        state = scope.get("state") or {}
        correlation_id = state.get("correlation_id") if isinstance(state, dict) else None
        if correlation_id is not None:
            span.set_attribute("hiring_platform.correlation_id", str(correlation_id))
        if error is not None:
            span.set_attribute("error.type", error)
            span.set_status(Status(StatusCode.ERROR))
        elif code is not None and code >= 500:
            span.set_attribute("error.type", str(code))
            span.set_status(Status(StatusCode.ERROR))


class TracingTransport(httpx.AsyncBaseTransport):
    """Wrap a transport: one CLIENT span and one duration measurement per request.

    With ``propagate`` the request carries ``traceparent`` so the receiving service joins the
    trace. It is on for this platform's own services (Outreach, Interview Agent, the identity
    provider) and off for third parties (job-board partners, Novu), which get no internal trace
    identifiers.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport, *, propagate: bool = True) -> None:
        self._inner = inner
        self._propagate = propagate

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        method = _method(request.method)
        port = request.url.port or (443 if request.url.scheme == "https" else 80)
        attributes: dict[str, Any] = {
            "http.request.method": method,
            "server.address": request.url.host,
            "server.port": port,
        }
        started = time.perf_counter()
        with tracer().start_as_current_span(
            method,
            kind=SpanKind.CLIENT,
            attributes=attributes,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            if self._propagate:
                for key, value in inject_trace_context().items():
                    request.headers[key] = value
            try:
                response = await self._inner.handle_async_request(request)
            except Exception as exc:
                error = type(exc).__qualname__
                span.set_attribute("error.type", error)
                span.set_status(Status(StatusCode.ERROR))
                instruments().http_client_duration.record(
                    time.perf_counter() - started, {**attributes, "error.type": error}
                )
                raise
            code = response.status_code
            span.set_attribute("http.response.status_code", code)
            measured = {**attributes, "http.response.status_code": code}
            if code >= 400:
                span.set_attribute("error.type", str(code))
                measured["error.type"] = str(code)
            if code >= 500:
                span.set_status(Status(StatusCode.ERROR))
            instruments().http_client_duration.record(time.perf_counter() - started, measured)
            return response

    async def aclose(self) -> None:
        await self._inner.aclose()


def instrumented_client(
    *, timeout: httpx.Timeout, propagate: bool = True, follow_redirects: bool = False
) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` whose every request is traced and measured."""

    return httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=follow_redirects,
        transport=TracingTransport(httpx.AsyncHTTPTransport(), propagate=propagate),
    )
