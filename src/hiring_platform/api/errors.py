"""Stable API error envelope and exception handlers.

The envelope matches the Outreach_Service: ``code``, ``message``, ``correlation_id``, ``retryable``
and optional field ``errors``. Unexpected exceptions never leak their message.
"""

import logging
from collections.abc import Sequence
from uuid import UUID, uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("hiring_platform.api")


class ErrorDetail(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    location: tuple[str | int, ...]
    code: str
    message: str


class ApiErrorEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    message: str
    correlation_id: UUID
    retryable: bool
    errors: tuple[ErrorDetail, ...] | None = None


class DomainError(Exception):
    """An expected failure that is safe to show to the caller."""

    def __init__(
        self,
        *,
        code: str,
        message: str,
        status_code: int,
        retryable: bool = False,
        errors: Sequence[ErrorDetail] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.errors = tuple(errors) if errors else None
        self.headers = headers


def unauthenticated() -> DomainError:
    return DomainError(
        code="unauthenticated",
        message="Authentication is required.",
        status_code=401,
        headers={"WWW-Authenticate": "Bearer"},
    )


def forbidden() -> DomainError:
    return DomainError(
        code="forbidden", message="The caller may not perform this action.", status_code=403
    )


def correlation_id_of(request: Request) -> UUID:
    value: UUID | None = getattr(request.state, "correlation_id", None)
    return value or uuid4()


def _response(
    status_code: int, envelope: ApiErrorEnvelope, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=envelope.model_dump(mode="json", exclude_none=True),
        headers={**(headers or {}), "X-Correlation-ID": str(envelope.correlation_id)},
    )


async def handle_domain_error(request: Request, exc: DomainError) -> JSONResponse:
    return _response(
        exc.status_code,
        ApiErrorEnvelope(
            code=exc.code,
            message=exc.message,
            correlation_id=correlation_id_of(request),
            retryable=exc.retryable,
            errors=exc.errors,
        ),
        exc.headers,
    )


async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Pydantic's error dicts include the offending input; only location, type and message leave.
    details = tuple(
        ErrorDetail(
            location=tuple(part for part in error["loc"] if isinstance(part, str | int)),
            code=error["type"],
            message=error["msg"],
        )
        for error in exc.errors()
    )
    return _response(
        422,
        ApiErrorEnvelope(
            code="request_validation_failed",
            message="The request did not satisfy the API contract.",
            correlation_id=correlation_id_of(request),
            retryable=False,
            errors=details,
        ),
    )


async def handle_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    codes = {404: "not_found", 405: "method_not_allowed"}
    return _response(
        exc.status_code,
        ApiErrorEnvelope(
            code=codes.get(exc.status_code, "http_error"),
            message=exc.detail if isinstance(exc.detail, str) else "The request failed.",
            correlation_id=correlation_id_of(request),
            retryable=False,
        ),
    )


async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    correlation_id = correlation_id_of(request)
    logger.error(
        "unhandled_exception",
        extra={"correlation_id": str(correlation_id), "exception_type": type(exc).__name__},
    )
    return _response(
        500,
        ApiErrorEnvelope(
            code="internal_error",
            message="The request could not be completed.",
            correlation_id=correlation_id,
            retryable=False,
        ),
    )


def install_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(DomainError, handle_domain_error)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, handle_validation_error)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, handle_http_error)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, handle_unexpected_error)
