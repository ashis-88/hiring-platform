"""boto3 client construction and error classification shared by the AWS adapters.

botocore clients are thread-safe, so one client per adapter is shared by every caller, including
the worker threads that async callers use (``asyncio.to_thread``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
    ReadTimeoutError,
)

from hiring_platform.readiness import ReadinessFailure, ReadinessFailureCode

_ACCESS_DENIED = frozenset(
    {
        "AccessDenied",
        "AccessDeniedException",
        "UnrecognizedClientException",
        "InvalidClientTokenId",
        "ExpiredToken",
        "ExpiredTokenException",
        "403",
    }
)
_NOT_FOUND = frozenset(
    {"NotFoundException", "ResourceNotFoundException", "NoSuchBucket", "NoSuchKey", "404"}
)

AWS_ERRORS: tuple[type[Exception], ...] = (ClientError, BotoCoreError)


def aws_client(service: str, *, region: str, timeout_seconds: float) -> Any:
    """One client for ``service``; credentials come from the default provider chain."""

    session = boto3.session.Session(region_name=region)
    return session.client(
        service,
        config=Config(
            connect_timeout=timeout_seconds,
            read_timeout=timeout_seconds,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


async def call[T](function: Callable[..., T], /, **kwargs: Any) -> T:
    """Run one blocking boto3 call off the event loop."""

    return await asyncio.to_thread(function, **kwargs)


def error_code(exc: BaseException) -> str | None:
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code")
        return str(code) if code is not None else None
    return None


def is_not_found(exc: BaseException) -> bool:
    return error_code(exc) in _NOT_FOUND


def is_access_denied(exc: BaseException) -> bool:
    return error_code(exc) in _ACCESS_DENIED or isinstance(exc, NoCredentialsError)


def readiness_failure(exc: BaseException, *, what: str) -> ReadinessFailure:
    """Translate an AWS failure into a fixed readiness code with a static detail."""

    if isinstance(exc, ReadinessFailure):
        return exc
    if is_access_denied(exc):
        return ReadinessFailure(ReadinessFailureCode.ACCESS_DENIED, f"{what}: access denied")
    if is_not_found(exc):
        return ReadinessFailure(ReadinessFailureCode.NOT_FOUND, f"{what}: not found")
    if isinstance(exc, ConnectTimeoutError | ReadTimeoutError):
        return ReadinessFailure(ReadinessFailureCode.TIMEOUT, f"{what}: timed out")
    if isinstance(exc, EndpointConnectionError):
        return ReadinessFailure(ReadinessFailureCode.UNREACHABLE, f"{what}: unreachable")
    if isinstance(exc, ClientError | BotoCoreError):
        return ReadinessFailure(ReadinessFailureCode.ERROR, f"{what}: request failed")
    return ReadinessFailure(ReadinessFailureCode.ERROR, f"{what}: probe failed")
