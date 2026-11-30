"""Correlation-ID middleware: one UUID per request, accepted from the caller when well formed."""

from uuid import UUID, uuid4

from starlette.types import ASGIApp, Message, Receive, Scope, Send

CORRELATION_HEADER = b"x-correlation-id"


class CorrelationIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        presented = next(
            (value for key, value in scope.get("headers", []) if key.lower() == CORRELATION_HEADER),
            None,
        )
        try:
            correlation_id = UUID(presented.decode("ascii")) if presented else uuid4()
        except (UnicodeDecodeError, ValueError):
            correlation_id = uuid4()
        scope.setdefault("state", {})["correlation_id"] = correlation_id

        async def send_with_correlation(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != CORRELATION_HEADER
                ]
                headers.append((CORRELATION_HEADER, str(correlation_id).encode("ascii")))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_correlation)
