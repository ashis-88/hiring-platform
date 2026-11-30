"""HTTP client wrapper shared by partner adapters: timeouts, classification and retries.

Retries cover timeouts, connection errors, 429 and 5xx with exponential backoff and ±25 % jitter;
a ``Retry-After`` header takes precedence (capped). 401/403 raise :class:`ProviderAuthError`
immediately, because repeating a rejected credential only gets an account locked.
"""

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from hiring_platform.sourcing.errors import (
    ProviderAuthError,
    ProviderNotFoundError,
    ProviderRequestError,
    ProviderUnavailableError,
)

logger = logging.getLogger("hiring_platform.sourcing.http")

MAX_RETRY_AFTER_SECONDS = 300.0


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 5
    base_seconds: float = 1.0
    factor: float = 2.0
    cap_seconds: float = 60.0
    jitter: float = 0.25

    def delay(self, attempt: int, rng: random.Random) -> float:
        """Delay before attempt ``attempt + 1`` (``attempt`` counts from 1)."""

        raw = min(self.cap_seconds, self.base_seconds * self.factor ** (attempt - 1))
        return max(0.0, raw * (1 + rng.uniform(-self.jitter, self.jitter)))


def retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            moment = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        seconds = (moment - datetime.now(UTC)).total_seconds()
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)


@dataclass
class ProviderHttp:
    client: httpx.AsyncClient
    provider: str
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    rng: random.Random = field(default_factory=random.Random)

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        last_problem = "no attempt made"
        for attempt in range(1, self.policy.max_attempts + 1):
            wait: float | None = None
            try:
                response = await self.client.request(method, url, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_problem = type(exc).__name__
            else:
                status = response.status_code
                if status < 400:
                    return response
                if status in (401, 403):
                    raise ProviderAuthError(f"{self.provider} rejected credentials ({status})")
                if status == 404:
                    raise ProviderNotFoundError(f"{self.provider} returned 404")
                if status == 429 or status >= 500:
                    last_problem = f"HTTP {status}"
                    wait = retry_after_seconds(response.headers.get("retry-after"))
                else:
                    raise ProviderRequestError(f"{self.provider} returned {status}")
            if attempt == self.policy.max_attempts:
                break
            delay = wait if wait is not None else self.policy.delay(attempt, self.rng)
            logger.info(
                "provider_retry",
                extra={
                    "provider": self.provider,
                    "attempt": attempt,
                    "problem": last_problem,
                    "delay_seconds": round(delay, 2),
                },
            )
            await self.sleep(delay)
        raise ProviderUnavailableError(
            f"{self.provider} unavailable after {self.policy.max_attempts} attempts: {last_problem}"
        )
