"""Worker health endpoints (V2 task 12.1, P5-REQ-073 criterion 4).

The worker has no web framework, so when ``worker_health_port`` is set it serves three read-only
JSON endpoints from a small HTTP/1.1 responder on ``asyncio.start_server``:

* ``GET /health/live``: 200 while a tick has finished within ``worker_liveness_stale_seconds``
  (or the worker started that recently), 503 once the loop is stuck. An orchestrator restarts a
  worker whose liveness fails.
* ``GET /health/ready``: ``{status, checks}``, the same contract as the API's
  ``/v1/health/ready``.
* ``GET /ready``: the composition and every capability probe, the same document as the API's
  ``/ready``.

Readiness runs the container's non-mutating probes (cached briefly, see ``readiness.py``). Every
response is ``Connection: close``; requests are bounded in size and time, and anything else is
answered 404/405/400 without reading further. Bind it to a private interface: like the API's
probes it is unauthenticated, and it reveals adapter names and status only.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from http import HTTPStatus
from typing import Any

from hiring_platform.container import ApplicationContainer
from hiring_platform.workers.supervisor import Worker

logger = logging.getLogger("hiring_platform.worker.health")

MAX_LINE_BYTES = 8192
MAX_HEADER_LINES = 64
REQUEST_TIMEOUT_SECONDS = 5.0


class WorkerHealthServer:
    def __init__(
        self,
        *,
        worker: Worker,
        container: ApplicationContainer,
        host: str,
        port: int,
        stale_seconds: float,
    ) -> None:
        self._worker = worker
        self._container = container
        self._host = host
        self._port = port
        self._stale_seconds = stale_seconds
        self._server: asyncio.Server | None = None

    @property
    def port(self) -> int | None:
        """The bound port (useful when configured as 0 in tests)."""

        if self._server is None or not self._server.sockets:
            return None
        return int(self._server.sockets[0].getsockname()[1])

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle, host=self._host, port=self._port, limit=MAX_LINE_BYTES
        )
        logger.info("worker_health_listening", extra={"port": self.port})

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def live(self) -> tuple[int, dict[str, Any]]:
        elapsed = self._worker.seconds_since_progress()
        healthy = elapsed < self._stale_seconds
        return (200 if healthy else 503), {
            "status": "ok" if healthy else "stale",
            "seconds_since_progress": int(elapsed),
        }

    async def ready(self) -> tuple[int, dict[str, Any]]:
        checks = await self._container.readiness_probe()
        healthy = all(value == "ok" for value in checks.values())
        return (200 if healthy else 503), {
            "status": "ok" if healthy else "unavailable",
            "checks": checks,
        }

    async def report(self) -> tuple[int, dict[str, Any]]:
        report = await self._container.readiness_report()
        return (200 if report.ready else 503), report.as_document()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                method, path = await self._read_request(reader)
            status, body = await self._route(method, path)
            await self._respond(writer, status, body, head=method == "HEAD")
        except (TimeoutError, ValueError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
            with contextlib.suppress(ConnectionError):
                await self._respond(writer, 400, {"status": "bad_request"}, head=False)
        except ConnectionError:
            pass
        except Exception as exc:  # noqa: BLE001 - a probe failure must not stop the server
            logger.warning(
                "worker_health_request_failed", extra={"exception_type": type(exc).__name__}
            )
            with contextlib.suppress(ConnectionError):
                await self._respond(writer, 503, {"status": "unavailable"}, head=False)
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    @staticmethod
    async def _read_request(reader: asyncio.StreamReader) -> tuple[str, str]:
        request_line = (await reader.readuntil(b"\n")).decode("latin-1").strip()
        parts = request_line.split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            raise ValueError("malformed request line")
        for _ in range(MAX_HEADER_LINES):
            if (await reader.readuntil(b"\n")) in {b"\r\n", b"\n"}:
                return parts[0].upper(), parts[1].split("?", 1)[0]
        raise ValueError("too many header lines")

    async def _route(self, method: str, path: str) -> tuple[int, dict[str, Any]]:
        routes = {"/health/live": self.live, "/health/ready": self.ready, "/ready": self.report}
        handler = routes.get(path)
        if handler is None:
            return 404, {"status": "not_found"}
        if method not in {"GET", "HEAD"}:
            return 405, {"status": "method_not_allowed"}
        return await handler()

    @staticmethod
    async def _respond(
        writer: asyncio.StreamWriter, status: int, body: dict[str, Any], *, head: bool
    ) -> None:
        payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
        reason = HTTPStatus(status).phrase
        headers = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(headers if head else headers + payload)
        await writer.drain()
