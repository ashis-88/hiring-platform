"""API-key authentication.

Keys are random 256-bit tokens prefixed ``hp_``. Only their SHA-256 digest is stored. The tenant
is unknown until a key is resolved, so lookup goes through the ``authenticate_api_key`` database
function rather than a tenant-scoped read; the application role has no direct access to the
``api_keys`` table.
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from hiring_platform.domain.enums import Role

KEY_PREFIX = "hp_"
_MAX_PRESENTED_LENGTH = 256


@dataclass(frozen=True, slots=True)
class Principal:
    key_id: UUID
    tenant_id: UUID
    role: Role

    @property
    def actor(self) -> str:
        """Audit actor label: never the key itself."""

        return f"api_key:{self.key_id}"

    def has_any_role(self, roles: frozenset[Role]) -> bool:
        return self.role is Role.ADMIN or self.role in roles


@dataclass(frozen=True, slots=True)
class StoredKey:
    key_id: UUID
    tenant_id: UUID
    role: Role
    digest: str


class ApiKeyStorePort(Protocol):
    async def find_active(self, digest: str) -> StoredKey | None: ...


def generate_api_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def digest_api_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class ApiKeyAuthenticator:
    def __init__(self, store: ApiKeyStorePort) -> None:
        self._store = store

    async def authenticate(self, presented: str | None) -> Principal | None:
        """Return the principal for a valid, unrevoked key, or ``None``. Never raises on bad
        input and never records the presented value."""

        if (
            not presented
            or len(presented) > _MAX_PRESENTED_LENGTH
            or not presented.startswith(KEY_PREFIX)
        ):
            return None
        digest = digest_api_key(presented)
        stored = await self._store.find_active(digest)
        if stored is None or not hmac.compare_digest(stored.digest, digest):
            return None
        return Principal(key_id=stored.key_id, tenant_id=stored.tenant_id, role=stored.role)


class InMemoryApiKeyStore:
    """Test adapter."""

    def __init__(self) -> None:
        self._keys: dict[str, StoredKey] = {}

    def add(self, key: str, *, key_id: UUID, tenant_id: UUID, role: Role) -> None:
        digest = digest_api_key(key)
        self._keys[digest] = StoredKey(key_id=key_id, tenant_id=tenant_id, role=role, digest=digest)

    def revoke(self, key: str) -> None:
        self._keys.pop(digest_api_key(key), None)

    async def find_active(self, digest: str) -> StoredKey | None:
        return self._keys.get(digest)
