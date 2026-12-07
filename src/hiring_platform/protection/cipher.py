"""A tenant's unwrapped keys, bound to that tenant, with typed seal/open helpers.

Obtained from :meth:`DataProtection.cipher` inside a tenant transaction (the key rows are under
row-level security) and usable after that transaction ends: it holds only in-memory material.
Sealing always uses the current version; opening uses whichever version the payload names, so a
tenant part-way through a key rotation reads both.

Encryption contexts name the column and row a value belongs to. They are part of the stored data:
a value sealed under one context opens only under the same one.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from hiring_platform.protection.envelope import (
    DecryptionError,
    KeyMaterial,
    associated_data,
    blind_index,
    open_sealed,
    payload_version,
    seal,
)


class UnknownKeyVersionError(DecryptionError):
    """The payload names a key version this tenant does not have."""


def contact_context(contact_id: UUID) -> str:
    return f"candidate_contacts.value:{contact_id}"


def raw_payload_context(record_id: UUID) -> str:
    return f"raw_source_records.payload:{record_id}"


def handoff_context(interview_id: UUID) -> str:
    return f"interviews.handoff:{interview_id}"


def report_context(interview_id: UUID) -> str:
    return f"interviews.report:{interview_id}"


def object_context(key: str) -> str:
    return f"object:{key}"


@dataclass(frozen=True, slots=True)
class TenantCipher:
    tenant_id: UUID
    current: KeyMaterial
    materials: Mapping[int, KeyMaterial] = field(repr=False)

    @property
    def version(self) -> int:
        return self.current.version

    def _aad(self, context: str) -> bytes:
        return associated_data(str(self.tenant_id), context)

    def seal(self, plaintext: bytes, *, context: str) -> bytes:
        return seal(plaintext, self.current, self._aad(context))

    def open(self, payload: bytes, *, context: str) -> bytes:
        version = payload_version(payload)
        material = self.materials.get(version)
        if material is None:
            raise UnknownKeyVersionError()
        return open_sealed(bytes(payload), material, self._aad(context))

    def seal_text(self, value: str, *, context: str) -> bytes:
        return self.seal(value.encode("utf-8"), context=context)

    def open_text(self, payload: bytes, *, context: str) -> str:
        return self.open(payload, context=context).decode("utf-8")

    def seal_json(self, value: Mapping[str, Any], *, context: str) -> bytes:
        body = json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
        return self.seal(body.encode("utf-8"), context=context)

    def open_json(self, payload: bytes, *, context: str) -> dict[str, Any]:
        value = json.loads(self.open(payload, context=context))
        if not isinstance(value, dict):
            raise DecryptionError()
        return value

    def contact_index(self, kind: str, normalized_value: str) -> bytes:
        """Blind index of a normalized contact value. The index key is carried unchanged across
        data-key rotations, so indexes never need recomputing on rotation."""

        return blind_index(self.current.index_key, f"contact:{kind}", normalized_value)
