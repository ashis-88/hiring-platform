"""Run the Outreach_Service locally for end-to-end tests, with the Hiring Platform registered as its
upstream system and, optionally, as its downstream service.

Run this with the Outreach_Service's own interpreter (its ``.venv``), not the Hiring Platform's,
from the Outreach_Service checkout:

    <outreach>/.venv/Scripts/python <hiring-platform>/scripts/e2e/outreach_local.py

The container is composed by ``candidate_outreach.runtime.build_container`` from a generated
environment (principals and local secrets), the way the Outreach_Service's own processes compose
theirs. No provider credentials are passed, so Bolna, Resend and Google Calendar are the
Outreach_Service's local clients and nothing leaves the machine. When
``OUTREACH_STATUS_WEBHOOK_SECRET`` is set the downstream webhook client is the real HTTP one, which
signs every status event with that secret.

Environment, Phase A (intake only):

- ``OUTREACH_DATABASE_URL``: a migrated Outreach_Service database (``postgresql+psycopg://...``)
- ``OUTREACH_PORT``: port on 127.0.0.1 (default 8000)
- ``OUTREACH_UPSTREAM_TOKEN``: bearer token the Hiring Platform presents for intake
  (``upstream_system`` with ``outreach:write``)
- ``OUTREACH_TENANT_ID``: the tenant every principal belongs to (the Hiring Platform tenant)

Phase B (the full chain), all optional:

- ``OUTREACH_EMBEDDED_WORKER=1``: run the worker supervisor inside the API process for the tenant.
  Required for the pipeline to run, because the local object and payload stores are in memory.
- ``OUTREACH_DOWNSTREAM_TOKEN``: bearer token for the Hiring Platform's handoff pulls
  (``downstream_service`` with ``candidate:read`` and ``cv:read``)
- ``OUTREACH_REVIEWER_TOKEN``: bearer token for review decisions (``review_operator``)
- ``OUTREACH_STATUS_WEBHOOK_SECRET``: the ``downstream-webhook-signing-key`` secret; the Hiring
  Platform's ``outreach-status-webhook-{tenant_id}`` secret must hold the same value
- ``OUTREACH_STATUS_EVENTS_URL``: once the API is live, subscribe this URL (the Hiring Platform's
  ``/v1/tenants/{tenant_id}/outreach/status-events``) through ``POST /v1/downstream-subscriptions``
  as a ``security_operator``
- ``OUTREACH_OPERATOR_TOKEN``: bearer token for that operator (generated when not given)
- ``OUTREACH_BOLNA_WEBHOOK_TOKEN``: the tenant's ``bolna-webhook-token-{tenant_id}`` secret, for
  native Bolna callbacks
- ``OUTREACH_CONTACT_PERMISSION_BASIS``: ``review`` (default) or ``upstream_attestation``
- ``OUTREACH_SWEEP_SECONDS``: idle sleep between worker sweeps (default 0.2)
"""

import asyncio
import json
import os
import secrets
import sys
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import uvicorn
from candidate_outreach.api.routes.providers import bolna_token_secret_name
from candidate_outreach.app import create_app
from candidate_outreach.config import Settings
from candidate_outreach.runtime import ENV_PRINCIPALS, ENV_SECRET_PREFIX, build_container
from candidate_outreach.security.contracts import Role, Scope

SIGNING_KEY_SECRET = "downstream-webhook-signing-key"


def log(event: str, **fields: object) -> None:
    details = " ".join(f"{key}={value}" for key, value in fields.items())
    print(f"{datetime.now(UTC).isoformat()} outreach-local {event} {details}".rstrip(), flush=True)


def secret_variable(name: str) -> str:
    return ENV_SECRET_PREFIX + name.upper().replace("-", "_")


def runtime_env(tenant: UUID, operator_token: str | None) -> dict[str, str]:
    def principal(principal_id: str, role: Role, *scopes: Scope) -> dict[str, Any]:
        return {
            "principal_id": principal_id,
            "tenant_id": str(tenant),
            "roles": [role.value],
            "scopes": [scope.value for scope in scopes],
        }

    principals = {
        os.environ["OUTREACH_UPSTREAM_TOKEN"]: principal(
            "hiring-platform", Role.UPSTREAM_SYSTEM, Scope.OUTREACH_WRITE
        )
    }
    optional = {
        "OUTREACH_DOWNSTREAM_TOKEN": principal(
            "hiring-platform-downstream",
            Role.DOWNSTREAM_SERVICE,
            Scope.CANDIDATE_READ,
            Scope.CV_READ,
        ),
        "OUTREACH_REVIEWER_TOKEN": principal(
            "e2e-reviewer", Role.REVIEW_OPERATOR, Scope.REVIEW_RESOLVE
        ),
    }
    for variable, value in optional.items():
        if os.environ.get(variable):
            principals[os.environ[variable]] = value
    if operator_token:
        principals[operator_token] = principal(
            "e2e-security-operator", Role.SECURITY_OPERATOR, Scope.SECURITY_AUDIT
        )

    env = {ENV_PRINCIPALS: json.dumps(principals)}
    if os.environ.get("OUTREACH_STATUS_WEBHOOK_SECRET"):
        env[secret_variable(SIGNING_KEY_SECRET)] = os.environ["OUTREACH_STATUS_WEBHOOK_SECRET"]
    if os.environ.get("OUTREACH_BOLNA_WEBHOOK_TOKEN"):
        env[secret_variable(bolna_token_secret_name(tenant))] = os.environ[
            "OUTREACH_BOLNA_WEBHOOK_TOKEN"
        ]
    return env


async def subscribe(base: str, operator_token: str, endpoint: str) -> None:
    """Register the Hiring Platform's status-event URL, unless an active subscription has it."""

    headers = {"Authorization": f"Bearer {operator_token}"}
    async with httpx.AsyncClient(base_url=base, headers=headers, timeout=30) as client:
        listed = await client.get("/downstream-subscriptions")
        listed.raise_for_status()
        body = listed.json()
        items = body.get("items", body) if isinstance(body, dict) else body
        if any(item["endpoint"] == endpoint and item["active"] for item in items):
            log("subscription_exists", endpoint=endpoint)
            return
        created = await client.post(
            "/downstream-subscriptions",
            json={"endpoint": endpoint, "signing_key_version": "v1"},
        )
        if created.status_code != 201:
            raise RuntimeError(f"subscription refused: {created.status_code} {created.text}")
        log(
            "subscription_created",
            id=created.json()["downstream_subscription_id"],
            endpoint=endpoint,
        )


async def serve(server: uvicorn.Server, port: int, operator_token: str | None) -> None:
    task = asyncio.create_task(server.serve())
    endpoint = os.environ.get("OUTREACH_STATUS_EVENTS_URL")
    if endpoint and operator_token:
        while not server.started:
            if task.done():
                await task
                return
            await asyncio.sleep(0.1)
        try:
            await subscribe(f"http://127.0.0.1:{port}/v1", operator_token, endpoint)
        except Exception:
            server.should_exit = True
            await task
            raise
    log("ready", port=port)
    await task


def main() -> None:
    tenant = UUID(os.environ["OUTREACH_TENANT_ID"])
    port = int(os.environ.get("OUTREACH_PORT", "8000"))
    operator_token = os.environ.get("OUTREACH_OPERATOR_TOKEN") or (
        f"operator-{secrets.token_hex(16)}"
        if os.environ.get("OUTREACH_STATUS_EVENTS_URL")
        else None
    )
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="test",
        database_url=os.environ["OUTREACH_DATABASE_URL"],
        contact_permission_basis=os.environ.get("OUTREACH_CONTACT_PERMISSION_BASIS", "review"),
        worker_sweep_interval_seconds=float(os.environ.get("OUTREACH_SWEEP_SECONDS", "0.2")),
    )
    container = build_container(settings, runtime_env(tenant, operator_token))
    embedded = os.environ.get("OUTREACH_EMBEDDED_WORKER") == "1"
    app = create_app(container=container, embedded_worker_tenants=(tenant,) if embedded else ())
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    log("starting", port=port, tenant=tenant, embedded_worker=embedded)
    if sys.platform == "win32":
        # psycopg's async mode needs a selector loop on Windows.
        asyncio.run(serve(server, port, operator_token), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(serve(server, port, operator_token))


if __name__ == "__main__":
    main()
