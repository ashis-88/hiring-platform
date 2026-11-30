"""Signed webhook delivery to the Hiring Platform.

The signature is HMAC-SHA256 over ``{timestamp}.{raw body}`` with the provider's webhook secret,
sent in ``x-webhook-signature`` with the Unix timestamp in ``x-webhook-timestamp``. It is
implemented here rather than imported so the fake stays independent of the receiver.
"""

import hashlib
import hmac
import json
import time
from typing import Any

import httpx


def sign(secret: str, timestamp: int, body: bytes) -> str:
    return hmac.new(
        secret.encode("utf-8"), str(timestamp).encode("ascii") + b"." + body, hashlib.sha256
    ).hexdigest()


def encode(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")


async def deliver(
    *,
    target_url: str,
    secret: str,
    payload: dict[str, Any],
    client: httpx.AsyncClient | None = None,
    timestamp: int | None = None,
) -> httpx.Response:
    body = encode(payload)
    moment = int(time.time()) if timestamp is None else timestamp
    headers = {
        "content-type": "application/json",
        "x-webhook-timestamp": str(moment),
        "x-webhook-signature": sign(secret, moment, body),
    }
    if client is not None:
        return await client.post(target_url, content=body, headers=headers)
    async with httpx.AsyncClient(timeout=30) as owned:
        return await owned.post(target_url, content=body, headers=headers)
