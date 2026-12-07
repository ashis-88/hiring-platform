"""``hiring-platform-worker``: runs the sourcing poller, slot expiry, the interview scheduler and
the outbox handlers.

The container is composed by ``composition.compose_runtime`` (V2 task 12.1), exactly as the API
composes its own. A refused configuration exits with ``EX_CONFIG`` (78) and lists every offence on
stderr. With ``HIRING_PLATFORM_WORKER_HEALTH_PORT`` set, the worker serves ``/health/live``,
``/health/ready`` and ``/ready`` (``workers/health.py``).

``--once`` runs one tick and exits, which is what the end-to-end harness and cron-style
deployments use. SIGINT/SIGTERM stop the loop after the current tick.
"""

import argparse
import asyncio
import logging
import signal
import sys

from hiring_platform.composition import compose_runtime
from hiring_platform.workers.health import WorkerHealthServer
from hiring_platform.workers.runtime import build_worker

logger = logging.getLogger("hiring_platform.worker")


async def _main(once: bool) -> None:
    container = compose_runtime("worker")
    settings = container.settings
    health: WorkerHealthServer | None = None
    try:
        worker = build_worker(container)
        stop = asyncio.Event()
        if sys.platform != "win32":
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, stop.set)
        if once:
            result = await worker.tick()
            logger.info("worker_tick", extra={"processed": result.processed})
            return
        if settings.worker_health_port is not None:
            health = WorkerHealthServer(
                worker=worker,
                container=container,
                host=settings.worker_health_host,
                port=settings.worker_health_port,
                stale_seconds=settings.worker_liveness_stale_seconds,
            )
            await health.start()
        logger.info("worker_started")
        await worker.run_forever(stop, settings.worker_interval_seconds)
    finally:
        if health is not None:
            await health.close()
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
