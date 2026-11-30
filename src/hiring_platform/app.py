"""FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from hiring_platform.api.errors import install_exception_handlers
from hiring_platform.api.middleware import CorrelationIdMiddleware
from hiring_platform.api.router import api_router
from hiring_platform.config import Settings, get_settings
from hiring_platform.container import ApplicationContainer
from hiring_platform.security.redaction import configure_json_logging


def create_app(
    settings: Settings | None = None, container: ApplicationContainer | None = None
) -> FastAPI:
    active = container or ApplicationContainer(settings=settings or get_settings())
    configure_json_logging(active.settings.log_level)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await active.close()

    app = FastAPI(
        title=active.settings.app_name,
        version=active.settings.app_version,
        docs_url="/docs" if active.settings.environment != "production" else None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.container = active
    app.add_middleware(CorrelationIdMiddleware)
    install_exception_handlers(app)
    app.include_router(api_router, prefix=active.settings.api_v1_prefix)
    return app
