"""Command-line entry point for the API.

psycopg's async driver cannot run on Windows' default Proactor event loop, so on Windows the
server is started on a selector loop. Containers run Linux and are unaffected.
"""

import asyncio
import sys

import uvicorn

from hiring_platform.app import create_app
from hiring_platform.config import get_settings


def run() -> None:
    settings = get_settings()
    config = uvicorn.Config(
        create_app(settings), host=settings.host, port=settings.port, log_config=None
    )
    server = uvicorn.Server(config)
    if sys.platform == "win32":
        asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(server.serve())


if __name__ == "__main__":
    run()
