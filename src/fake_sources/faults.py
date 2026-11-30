"""Fault injection applied to every partner API request, before authentication.

Order: latency, then a pending 429 burst, then forced authentication failure, then the random
5xx error rate. Random errors draw from the state's seeded generator, so a test run is repeatable.
"""

import asyncio

from fastapi import HTTPException

from fake_sources.state import FakeState


async def apply_faults(state: FakeState, provider: str) -> None:
    state.requests_served += 1
    faults = state.faults
    if faults.provider is not None and faults.provider != provider:
        return
    if faults.latency_ms:
        await asyncio.sleep(faults.latency_ms / 1000)
    if faults.burst_429 > 0:
        state.faults = faults.model_copy(update={"burst_429": faults.burst_429 - 1})
        raise HTTPException(
            status_code=429,
            detail={"error": "RATE_LIMITED"},
            headers={"Retry-After": str(faults.retry_after_seconds)},
        )
    if faults.auth_fail:
        raise HTTPException(status_code=401, detail={"error": "CREDENTIALS_REVOKED"})
    if faults.error_rate and state.random.random() < faults.error_rate:
        raise HTTPException(status_code=503, detail={"error": "TEMPORARILY_UNAVAILABLE"})
