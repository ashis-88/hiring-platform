"""``SecretProviderPort`` over AWS Secrets Manager, cached and rotation aware (V2 task 12.1).

* ``get(name)`` reads the ``AWSCURRENT`` stage of ``<secrets_manager_prefix><name>``. The value
  must be a non-empty ``SecretString`` (or UTF-8 ``SecretBinary``).
* Values are cached for ``secrets_cache_ttl_seconds``. When a refresh fails for a transient
  reason (throttling, network), the cached value is served for at most
  ``secrets_max_stale_seconds`` more. A secret that is gone or not readable is never served
  stale: that is a configuration answer, not an outage, and it is raised as
  ``SecretNotFoundError`` so callers fail closed exactly as with the local provider.
* Rotation needs no code or configuration change: after the TTL the next read fetches the new
  ``AWSCURRENT``. A consumer that sees its credential rejected calls ``invalidate(name)`` so the
  next read fetches the rotated value at once (the Novu notifier does).
* Readiness is ``DescribeSecret`` for each declared secret name: it exists, is not scheduled for
  deletion and has an ``AWSCURRENT`` version. It never reads a secret value.

The port is synchronous, so a cache miss blocks the calling thread for one Secrets Manager round
trip (bounded by ``aws_timeout_seconds``); with the default TTL that is one call per secret every
five minutes. Per-tenant secret names (partner credentials, webhook secrets) cannot be declared
ahead of time and are not probed.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from hiring_platform.managed.aws.clients import (
    AWS_ERRORS,
    call,
    is_access_denied,
    is_not_found,
    readiness_failure,
)
from hiring_platform.readiness import ReadinessFailure, ReadinessFailureCode
from hiring_platform.security.secrets import (
    SecretNotFoundError,
    SecretValue,
    validate_secret_name,
)

CURRENT_STAGE = "AWSCURRENT"


class SecretProviderUnavailableError(RuntimeError):
    """Secrets Manager could not answer and no usable cached value exists. Retryable."""


@dataclass(frozen=True, slots=True)
class _Cached:
    value: str
    fetched_at: float


class AwsSecretsManagerProvider:
    """Resolve secret names through Secrets Manager with a bounded, stale-tolerant cache."""

    adapter_name = "aws-secrets-manager"
    readiness_capability = "secret_provider.describe_secret"

    def __init__(
        self,
        *,
        client: Any,
        name_prefix: str = "",
        cache_ttl_seconds: float = 300.0,
        max_stale_seconds: float = 900.0,
        declared_names: Iterable[str] = (),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._prefix = name_prefix
        self._ttl = cache_ttl_seconds
        self._max_stale = max_stale_seconds
        self._declared = tuple(
            dict.fromkeys(validate_secret_name(name) for name in declared_names if name)
        )
        self._clock = clock
        self._cache: dict[str, _Cached] = {}
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    @property
    def declared_names(self) -> tuple[str, ...]:
        return self._declared

    def get(self, name: str) -> SecretValue:
        validate_secret_name(name)
        cached = self._cache.get(name)
        if cached is not None and self._clock() - cached.fetched_at < self._ttl:
            return SecretValue(cached.value)
        with self._lock_for(name):
            cached = self._cache.get(name)
            now = self._clock()
            if cached is not None and now - cached.fetched_at < self._ttl:
                return SecretValue(cached.value)
            try:
                value = self._fetch(name)
            except SecretNotFoundError:
                self._cache.pop(name, None)
                raise
            except SecretProviderUnavailableError:
                if cached is not None and now - cached.fetched_at < self._ttl + self._max_stale:
                    return SecretValue(cached.value)
                raise
            self._cache[name] = _Cached(value, self._clock())
            return SecretValue(value)

    def invalidate(self, name: str) -> None:
        """Drop the cached value of ``name`` so the next read fetches the current version."""

        self._cache.pop(name, None)

    def probe(self) -> None:
        """Synchronous readiness: ``DescribeSecret`` per declared name, never a value read."""

        for name in self._declared:
            try:
                response = self._client.describe_secret(SecretId=self._secret_id(name))
            except AWS_ERRORS as exc:
                raise readiness_failure(exc, what="declared secret") from exc
            if response.get("DeletedDate") is not None:
                raise ReadinessFailure(
                    ReadinessFailureCode.NOT_FOUND, "a declared secret is scheduled for deletion"
                )
            stages = response.get("VersionIdsToStages") or {}
            if not any(CURRENT_STAGE in labels for labels in stages.values()):
                raise ReadinessFailure(
                    ReadinessFailureCode.MISCONFIGURED, "a declared secret has no AWSCURRENT version"
                )

    async def readiness_check(self) -> None:
        await call(self.probe)

    def _lock_for(self, name: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(name, threading.Lock())

    def _fetch(self, name: str) -> str:
        try:
            response = self._client.get_secret_value(
                SecretId=self._secret_id(name), VersionStage=CURRENT_STAGE
            )
        except AWS_ERRORS as exc:
            if is_not_found(exc) or is_access_denied(exc):
                raise SecretNotFoundError(f"secret {name!r} is not available") from None
            raise SecretProviderUnavailableError("the secret store is unavailable") from None
        value: str | None = None
        if isinstance(response.get("SecretString"), str):
            value = response["SecretString"]
        elif isinstance(response.get("SecretBinary"), bytes):
            try:
                value = response["SecretBinary"].decode("utf-8")
            except UnicodeDecodeError:
                value = None
        if not value:
            raise SecretNotFoundError(f"secret {name!r} has no usable value")
        return value

    def _secret_id(self, name: str) -> str:
        return f"{self._prefix}{name}"

    def __repr__(self) -> str:
        return f"AwsSecretsManagerProvider(prefix={self._prefix!r})"
