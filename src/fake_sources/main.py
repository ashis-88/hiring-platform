"""``fake-sources`` command."""

import uvicorn

from fake_sources.app import create_app
from fake_sources.config import FakeSettings


def run() -> None:
    settings = FakeSettings()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    run()
