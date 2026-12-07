"""``hiring-platform-data-protection``: operate envelope encryption and retention.

Commands (all use the service's normal configuration and runtime database role):

- ``status [--tenant ID]``: per tenant, the active key version and how many values are still
  plaintext or under a retired key. All zeros is the evidence that migration 0005's backfill is
  complete.
- ``backfill [--tenant ID]``: encrypt legacy plaintext and re-encrypt retired versions until done.
- ``rotate --tenant ID``: activate a new data-key version (audited); run ``backfill`` afterwards.
- ``retention-sweep [--tenant ID]``: run the retention sweep now, ignoring the interval.

The worker does ``backfill`` and ``retention-sweep`` continuously; this tool is for deployments,
migrations and evidence.
"""

import argparse
import asyncio
import json
import sys
from uuid import UUID, uuid4

from hiring_platform.config import get_settings
from hiring_platform.container import ApplicationContainer
from hiring_platform.privacy.retention import RetentionSweeper
from hiring_platform.protection.backfill import DataProtectionBackfill
from hiring_platform.protection.session import rotate_tenant_key, tenant_cipher
from hiring_platform.security.redaction import configure_json_logging
from hiring_platform.workers.outbox import Outbox


async def _main(args: argparse.Namespace) -> int:
    settings = get_settings()
    configure_json_logging(settings.log_level)
    container = ApplicationContainer(settings=settings)
    try:
        outbox = Outbox(container.db, owner="data-protection-cli")
        tenants = [args.tenant] if args.tenant else await outbox.tenants()
        backfill = DataProtectionBackfill(
            container.db,
            container.storage,
            outbox.tenants,
            batch_size=settings.data_protection_backfill_batch_size,
        )
        if args.command == "status":
            report: dict[str, object] = {}
            for tenant_id in tenants:
                async with container.db.tenant_transaction(tenant_id) as session:
                    version = (await tenant_cipher(session)).version
                report[str(tenant_id)] = {
                    "key_version": version,
                    "pending": await backfill.pending(tenant_id),
                }
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        if args.command == "backfill":
            counts = await backfill.run_until_done(tenants)
            print(json.dumps(counts.as_dict(), sort_keys=True))
            return 1 if counts.failed else 0
        if args.command == "rotate":
            if not args.tenant:
                print("rotate needs --tenant", file=sys.stderr)
                return 2
            async with container.db.tenant_transaction(args.tenant) as session:
                version = await rotate_tenant_key(
                    session, actor="system:data-protection-cli", correlation_id=uuid4()
                )
            print(json.dumps({"tenant_id": str(args.tenant), "key_version": version}))
            return 0
        if args.command == "retention-sweep":
            sweeper = RetentionSweeper(
                container.db,
                container.storage,
                outbox.tenants,
                batch_size=settings.retention_batch_size,
            )
            totals = {str(t): (await sweeper.sweep(t)).as_dict() for t in tenants}
            print(json.dumps(totals, indent=2, sort_keys=True))
            return 0
        return 2
    finally:
        await container.close()


def run() -> None:
    parser = argparse.ArgumentParser(prog="hiring-platform-data-protection")
    parser.add_argument(
        "command", choices=["status", "backfill", "rotate", "retention-sweep"], help="action"
    )
    parser.add_argument("--tenant", type=UUID, default=None, help="limit to one tenant")
    args = parser.parse_args()
    if sys.platform == "win32":
        raise SystemExit(asyncio.run(_main(args), loop_factory=asyncio.SelectorEventLoop))
    raise SystemExit(asyncio.run(_main(args)))


if __name__ == "__main__":
    run()
