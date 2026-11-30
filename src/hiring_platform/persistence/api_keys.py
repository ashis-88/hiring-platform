"""PostgreSQL adapters for API keys.

:class:`DatabaseApiKeyStore` resolves keys through the ``authenticate_api_key`` SECURITY DEFINER
function, the only path the application role has to that table. :func:`issue_api_key` writes the
table directly and therefore needs the migrator (or another privileged) connection; it is meant for
seed scripts and administration, not request handling.
"""

from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.domain.enums import Role
from hiring_platform.persistence.database import Database
from hiring_platform.security.api_keys import StoredKey, digest_api_key, generate_api_key


class DatabaseApiKeyStore:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def find_active(self, digest: str) -> StoredKey | None:
        async with self._database.session() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT key_id, tenant_id, role, digest FROM authenticate_api_key(:digest)"
                    ),
                    {"digest": digest},
                )
            ).one_or_none()
        if row is None:
            return None
        return StoredKey(
            key_id=row.key_id, tenant_id=row.tenant_id, role=Role(row.role), digest=row.digest
        )


async def issue_api_key(
    session: AsyncSession, *, tenant_id: UUID, role: Role, label: str
) -> tuple[UUID, str]:
    """Create a key and return ``(key_id, plaintext)``. The plaintext is never stored."""

    key_id = uuid4()
    plaintext = generate_api_key()
    await session.execute(
        text(
            "INSERT INTO api_keys (id, tenant_id, digest, role, label) "
            "VALUES (:id, :tenant_id, :digest, :role, :label)"
        ),
        {
            "id": key_id,
            "tenant_id": tenant_id,
            "digest": digest_api_key(plaintext),
            "role": role.value,
            "label": label,
        },
    )
    return key_id, plaintext
