"""Versioned API router."""

from fastapi import APIRouter

from hiring_platform.api.routes import health, session

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(session.router)
