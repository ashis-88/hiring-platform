"""Command-line entry point for the API.

The container is composed by ``composition.compose_runtime`` (V2 task 12.1), the same way the
worker composes its own, so the API and the worker agree on which adapters are live. A refused
configuration exits with ``EX_CONFIG`` (78) and lists every offence on stderr.

psycopg's async driver cannot run on Windows' default Proactor event loop, so on Windows the
server is started on a selector loop. Containers run Linux and are unaffected.
"""

import asyncio
import sys

import uvicorn

from hiring_platform.app import create_app
from hiring_platform.composition import compose_runtime


def run() -> None:
    container = compose_runtime("api")
    settings = container.settings
    config = uvicorn.Config(
        create_app(container=container), host=settings.host, port=settings.port, log_config=None
    )
    server = uvicorn.Server(config)
    if sys.platform == "win32":
        asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(server.serve())


if __name__ == "__main__":
    run()
