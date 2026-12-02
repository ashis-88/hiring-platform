"""``fake-sources`` command. Local and test only."""

import os
import sys

import uvicorn

from fake_sources.app import create_app
from fake_sources.config import FakeSettings

_PRODUCTION_LIKE = frozenset({"staging", "production"})


def run() -> None:
    # Fake_Sources serves synthetic partner data. It must never run beside a staging or
    # production deployment of the platform (V2 task 13).
    environment = os.environ.get("HIRING_PLATFORM_ENVIRONMENT", "local").strip().lower()
    if environment in _PRODUCTION_LIKE:
        sys.exit(f"fake-sources refuses to start with HIRING_PLATFORM_ENVIRONMENT={environment}")
    settings = FakeSettings()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    run()
