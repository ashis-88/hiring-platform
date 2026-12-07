"""Versioned API router."""

from fastapi import APIRouter

from hiring_platform.api.routes import (
    applications,
    candidates,
    connectors,
    health,
    interviews,
    jobs,
    operator,
    outreach_events,
    privacy,
    session,
    sourcing,
    webhooks,
)

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(session.router)
api_router.include_router(jobs.router)
api_router.include_router(sourcing.router)
api_router.include_router(applications.router)
api_router.include_router(webhooks.router)
api_router.include_router(outreach_events.router)
api_router.include_router(interviews.router)
api_router.include_router(candidates.router)
api_router.include_router(operator.router)
api_router.include_router(connectors.router)
api_router.include_router(privacy.router)
