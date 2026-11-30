"""Object-storage port for CV files.

Keys are content-addressed (``cv/{tenant}/{candidate}/{sha256}``), so writing the same file twice
is harmless and a write that commits no database row leaves only an unreferenced object. The local
adapter stores files under a directory and is forbidden in staging and production.
"""

import asyncio
import os
import re
from pathlib import Path
from typing import Protocol, runtime_checkable
from uuid import UUID

from hiring_platform.domain.enums import PRODUCTION_LIKE_ENVIRONMENTS, Environment

_KEY = re.compile(r"^[a-z0-9][a-z0-9/_.-]{0,511}$")


class ObjectNotFoundError(LookupError):
    pass


@runtime_checkable
class ObjectStoragePort(Protocol):
    async def put(self, key: str, content: bytes, content_type: str) -> None: ...

    async def get(self, key: str) -> bytes: ...

    def probe(self) -> None: ...


def cv_object_key(tenant_id: UUID, candidate_id: UUID, sha256: str) -> str:
    return f"cv/{tenant_id}/{candidate_id}/{sha256}"


def validate_key(key: str) -> str:
    if not _KEY.fullmatch(key) or ".." in key.split("/"):
        raise ValueError("invalid object key")
    return key


class LocalFilesystemObjectStorage:
    def __init__(self, root: Path, *, environment: Environment) -> None:
        if environment in PRODUCTION_LIKE_ENVIRONMENTS:
            raise RuntimeError("local object storage is forbidden in this environment")
        self._root = root.resolve()

    def _path(self, key: str) -> Path:
        path = (self._root / validate_key(key)).resolve()
        if self._root not in path.parents:
            raise ValueError("invalid object key")
        return path

    async def put(self, key: str, content: bytes, content_type: str) -> None:
        path = self._path(key)

        def write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_bytes(content)
            os.replace(temporary, path)

        await asyncio.to_thread(write)

    async def get(self, key: str) -> bytes:
        path = self._path(key)
        try:
            return await asyncio.to_thread(path.read_bytes)
        except FileNotFoundError as exc:
            raise ObjectNotFoundError(key) from exc

    def probe(self) -> None:
        self._root.mkdir(parents=True, exist_ok=True)


class InMemoryObjectStorage:
    """Test adapter."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}

    async def put(self, key: str, content: bytes, content_type: str) -> None:
        self.objects[validate_key(key)] = (content, content_type)

    async def get(self, key: str) -> bytes:
        try:
            return self.objects[key][0]
        except KeyError as exc:
            raise ObjectNotFoundError(key) from exc

    def probe(self) -> None:
        return None
