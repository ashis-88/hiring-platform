"""Sealed CV objects and stored Outreach requests in object storage.

The storage adapter (local directory, or the deployment's object store) only ever receives sealed
bytes for new objects. Each object is sealed with associated data naming its key, so an object
copied to another key, tenant or candidate does not open.

A sealed CV is written under ``<content-addressed key>.sealed``: the legacy plaintext object at the
plain key is left for the backfill to remove, and a reader can never confuse the two.
"""

from hiring_platform.cv.storage import ObjectStoragePort
from hiring_platform.persistence.models import CandidateCV
from hiring_platform.protection.cipher import TenantCipher
from hiring_platform.protection.fields import (
    ProtectedDataUnavailableError,
    open_object,
    seal_object,
    sealed_cv_key,
)

SEALED_CONTENT_TYPE = "application/octet-stream"


async def put_sealed_cv(
    storage: ObjectStoragePort, cipher: TenantCipher, plain_key: str, content: bytes
) -> str:
    """Seal and store a CV. Returns the object key to record on the CV row."""

    key = sealed_cv_key(plain_key)
    await storage.put(key, seal_object(cipher, key, content), SEALED_CONTENT_TYPE)
    return key


async def read_cv(storage: ObjectStoragePort, cipher: TenantCipher, cv: CandidateCV) -> bytes:
    """The CV's plaintext bytes. Raises :class:`ObjectNotFoundError` when the object is missing
    and :class:`ProtectedDataUnavailableError` when retention or erasure purged it."""

    if cv.purged_at is not None or cv.object_key is None:
        raise ProtectedDataUnavailableError("candidate_cv")
    data = await storage.get(cv.object_key)
    return open_object(cipher, cv.object_key, data, sealed=cv.key_version is not None)


async def put_sealed_object(
    storage: ObjectStoragePort, cipher: TenantCipher, key: str, content: bytes
) -> None:
    """Seal and store an object whose key is fixed (stored Outreach requests)."""

    await storage.put(key, seal_object(cipher, key, content), SEALED_CONTENT_TYPE)


async def read_object(storage: ObjectStoragePort, cipher: TenantCipher, key: str) -> bytes:
    """Read an object written by :func:`put_sealed_object`, or a legacy plaintext one."""

    return open_object(cipher, key, await storage.get(key), sealed=None)
