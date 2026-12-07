"""The tenant cipher of a tenant transaction.

:meth:`Database.tenant_transaction` records the bound tenant and the process's
:class:`DataProtection` on the session, so code that already holds a tenant transaction reaches
the tenant's keys without a second dependency: the transaction is what grants access to them (the
key rows are under row-level security). The cipher is cached on the session for the rest of the
transaction.

Objects written to storage outside the database (CVs, stored Outreach requests) must be sealed
under a key whose row has **committed**, or a rolled-back first-use provisioning would leave an
object no key can open. :func:`committed_cipher` provides that.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.persistence.database import (
    SESSION_PROTECTION_KEY,
    SESSION_TENANT_KEY,
    Database,
)
from hiring_platform.protection.cipher import TenantCipher
from hiring_platform.protection.service import DataProtection

TENANT_KEY = SESSION_TENANT_KEY
PROTECTION_KEY = SESSION_PROTECTION_KEY
_CIPHER_KEY = "hiring_platform.tenant_cipher"


class ProtectionNotConfiguredError(RuntimeError):
    """No data protection is attached to the database, or the session has no bound tenant."""


def bound_tenant(session: AsyncSession) -> UUID:
    tenant_id = session.info.get(TENANT_KEY)
    if not isinstance(tenant_id, UUID):
        raise ProtectionNotConfiguredError("the session is not a tenant transaction")
    return tenant_id


def session_protection(session: AsyncSession) -> DataProtection:
    protection = session.info.get(PROTECTION_KEY)
    if not isinstance(protection, DataProtection):
        raise ProtectionNotConfiguredError(
            "no data protection is attached to the database; protected data cannot be read or "
            "written"
        )
    return protection


async def tenant_cipher(session: AsyncSession) -> TenantCipher:
    cached = session.info.get(_CIPHER_KEY)
    if isinstance(cached, TenantCipher):
        return cached
    cipher = await session_protection(session).cipher(session, bound_tenant(session))
    session.info[_CIPHER_KEY] = cipher
    return cipher


def forget_cipher(session: AsyncSession) -> None:
    """Drop the cached cipher, after a rotation in the same transaction."""

    session.info.pop(_CIPHER_KEY, None)


async def rotate_tenant_key(session: AsyncSession, *, actor: str, correlation_id: UUID) -> int:
    """Rotate the bound tenant's data key in this transaction. Returns the active version."""

    version = await session_protection(session).rotate(
        session, bound_tenant(session), actor=actor, correlation_id=correlation_id
    )
    forget_cipher(session)
    return version


async def committed_cipher(database: Database, tenant_id: UUID) -> TenantCipher:
    """The tenant's cipher from its own committed transaction."""

    async with database.tenant_transaction(tenant_id) as session:
        return await tenant_cipher(session)
