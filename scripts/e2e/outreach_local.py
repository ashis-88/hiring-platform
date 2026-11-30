"""Run the Outreach_Service locally for end-to-end tests, with the Hiring Platform registered as its
upstream system.

Run this with the Outreach_Service's own interpreter (its ``.venv``), not the Hiring Platform's:

    <outreach>/.venv/Scripts/python scripts/e2e/outreach_local.py

Environment:

- ``OUTREACH_DATABASE_URL``: a migrated Outreach_Service database (``postgresql+psycopg://...``)
- ``OUTREACH_PORT``: port to listen on (default 8000)
- ``OUTREACH_UPSTREAM_TOKEN``: bearer token the Hiring Platform will present
- ``OUTREACH_TENANT_ID``: tenant the token belongs to (must match the Hiring Platform tenant)

Outbound providers (Bolna, Resend, Google Calendar) use the Outreach_Service's local fakes, so
nothing leaves the machine.
"""

import asyncio
import os
import sys
from uuid import UUID

import uvicorn
from candidate_outreach.api.dependencies import LocalAuthenticator
from candidate_outreach.app import create_app
from candidate_outreach.config import Settings
from candidate_outreach.container import ApplicationContainer
from candidate_outreach.providers.bolna import LocalBolnaCallClient
from candidate_outreach.providers.google_calendar import LocalGoogleCalendarClient
from candidate_outreach.providers.resend import LocalResendClient
from candidate_outreach.security.contracts import AuthenticatedPrincipal, Role, Scope


def main() -> None:
    environment = "test"
    principal = AuthenticatedPrincipal(
        principal_id="hiring-platform",
        tenant_id=UUID(os.environ["OUTREACH_TENANT_ID"]),
        roles=frozenset({Role.UPSTREAM_SYSTEM}),
        scopes=frozenset({Scope.OUTREACH_WRITE}),
        authenticated=True,
        authentication_method="e2e-local",
    )
    container = ApplicationContainer(
        settings=Settings(
            environment=environment, database_url=os.environ["OUTREACH_DATABASE_URL"]
        ),
        authenticator=LocalAuthenticator(
            {os.environ["OUTREACH_UPSTREAM_TOKEN"]: principal}, environment=environment
        ),
        bolna_client=LocalBolnaCallClient(environment=environment),
        resend_client=LocalResendClient(environment=environment),
        google_calendar_client=LocalGoogleCalendarClient(environment=environment),
    )
    config = uvicorn.Config(
        create_app(container=container),
        host="127.0.0.1",
        port=int(os.environ.get("OUTREACH_PORT", "8000")),
        log_level="warning",
    )
    server = uvicorn.Server(config)
    if sys.platform == "win32":
        asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(server.serve())


if __name__ == "__main__":
    main()
