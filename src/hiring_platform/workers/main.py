"""``hiring-platform-worker``: runs the sourcing poller, slot expiry, the interview scheduler and
the outbox handlers.

``--once`` runs one tick and exits, which is what the end-to-end harness and cron-style
deployments use. SIGINT/SIGTERM stop the loop after the current tick.
"""

import argparse
import asyncio
import logging
import signal
import sys

from hiring_platform.config import get_settings
from hiring_platform.container import ApplicationContainer
from hiring_platform.security.redaction import configure_json_logging
from hiring_platform.workers.runtime import build_worker

logger = logging.getLogger("hiring_platform.worker")


async def _main(once: bool) -> None:
    settings = get_settings()
    configure_json_logging(settings.log_level)
    container = ApplicationContainer(settings=settings)
    worker = build_worker(container)
    stop = asyncio.Event()
    if sys.platform != "win32":
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
    try:
        if once:
            result = await worker.tick()
            logger.info("worker_tick", extra={"processed": result.processed})
        else:
            logger.info("worker_started")
            await worker.run_forever(stop, settings.worker_interval_seconds)
    finally:
        await container.close()


def run() -> None:
    parser = argparse.ArgumentParser(prog="hiring-platform-worker")
    parser.add_argument("--once", action="store_true", help="run one tick and exit")
    args = parser.parse_args()
    if sys.platform == "win32":
        asyncio.run(_main(args.once), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(_main(args.once))


if __name__ == "__main__":
    run()
