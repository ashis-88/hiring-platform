"""Envelope encryption primitives (V2 task 12, P5-REQ-019 criterion 3, ARCH-INV-09).

Pure cryptography with no database or I/O, so it is unit-tested without a container. The concepts
follow AI HRMS ``packages/crypto`` (``envelope.ts``): a per-tenant data key encrypts values, a
separate per-tenant index key computes blind indexes, both are stored wrapped by a key-encrypting
key held outside the database, and every ciphertext names its key version.

Why the application encrypts, not PostgreSQL: with ``pgcrypto`` the plaintext would travel as a
bind parameter and could surface in ``pg_stat_statements``, slow-query logs or an error message.
Here the database only ever sees ciphertext, a keyed digest and a masked fragment.

Wire format of a sealed value (identical layout to AI HRMS)::

    key_version (4 bytes, big-endian) | iv (12 bytes) | tag (16 bytes) | ciphertext

AES-256-GCM with a 16-byte tag. Every value is sealed with associated data naming the tenant and
the column and row it belongs to, so a ciphertext copied into another row, column or tenant fails
to open instead of decrypting into the wrong place.
"""

import hashlib
import hmac
import os
import struct
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_BYTES = 32
IV_BYTES = 12
TAG_BYTES = 16
VERSION_BYTES = 4
BLIND_INDEX_BYTES = 32
_HEADER = struct.Struct(">I")
# Associated-data prefix; bump it only together with a re-encryption of every value.
AAD_PREFIX = b"hiring-platform/envelope-v1"


class InvalidKeyError(ValueError):
    """Key material of the wrong size. The message never contains key bytes."""


class DecryptionError(Exception):
    """The value could not be decrypted.

    Deliberately says nothing about why: distinguishing a wrong key from tampering or truncation
    is an oracle, and none of them is actionable by the caller.
    """

    def __init__(self) -> None:
        super().__init__("the value could not be decrypted")


@dataclass(frozen=True, slots=True)
class KeyMaterial:
    """One version of a tenant's keys, unwrapped. ``repr`` never shows the bytes."""

    version: int
    data_key: bytes
    index_key: bytes

    def __post_init__(self) -> None:
        if self.version < 1:
            raise InvalidKeyError("key version must be at least 1")
        if len(self.data_key) != KEY_BYTES:
            raise InvalidKeyError(f"data key must be {KEY_BYTES} bytes")
        if len(self.index_key) != KEY_BYTES:
            raise InvalidKeyError(f"index key must be {KEY_BYTES} bytes")

    def __repr__(self) -> str:
        return f"KeyMaterial(version={self.version}, ****)"

    __str__ = __repr__


def new_key() -> bytes:
    return os.urandom(KEY_BYTES)


def associated_data(tenant_id: str, context: str) -> bytes:
    """``context`` names where the value lives, e.g. ``candidate_contacts.value:<row id>``."""

    if not context or "\x00" in context or "\x00" in tenant_id:
        raise ValueError("an encryption context is required")
    return b"\x00".join((AAD_PREFIX, tenant_id.encode("ascii"), context.encode("utf-8")))


def seal(plaintext: bytes, material: KeyMaterial, aad: bytes) -> bytes:
    iv = os.urandom(IV_BYTES)
    # cryptography returns ciphertext || tag; the stored layout puts the tag first.
    sealed = AESGCM(material.data_key).encrypt(iv, plaintext, aad)
    body, tag = sealed[:-TAG_BYTES], sealed[-TAG_BYTES:]
    return _HEADER.pack(material.version) + iv + tag + body


def payload_version(payload: bytes) -> int:
    """The key version a sealed payload was written with."""

    if len(payload) < VERSION_BYTES:
        raise DecryptionError()
    version: int = _HEADER.unpack_from(payload, 0)[0]
    return version


def open_sealed(payload: bytes, material: KeyMaterial, aad: bytes) -> bytes:
    # Checked before slicing: a short buffer would otherwise yield a truncated tag.
    if len(payload) < VERSION_BYTES + IV_BYTES + TAG_BYTES:
        raise DecryptionError()
    if payload_version(payload) != material.version:
        raise DecryptionError()
    iv = payload[VERSION_BYTES : VERSION_BYTES + IV_BYTES]
    tag = payload[VERSION_BYTES + IV_BYTES : VERSION_BYTES + IV_BYTES + TAG_BYTES]
    body = payload[VERSION_BYTES + IV_BYTES + TAG_BYTES :]
    try:
        return AESGCM(material.data_key).decrypt(iv, body + tag, aad)
    except InvalidTag:
        raise DecryptionError() from None


def blind_index(index_key: bytes, kind: str, normalized_value: str) -> bytes:
    """``HMAC-SHA256(index_key, kind || 0x1f || value)`` for exact-match lookup.

    The caller passes the value already normalized (``ingestion/normalize.py``: lower-cased
    e-mail, E.164 phone). **The normalization and this layout are part of the stored data**:
    changing either invalidates every stored index and needs a re-index. ``kind`` separates
    domains, so an e-mail and a phone with equal text never collide.

    HMAC rather than a bare hash: phone numbers have a small search space, and a plain digest
    would be reversed by enumeration. The key is per tenant, so equal values are only linkable
    within one tenant.
    """

    if len(index_key) != KEY_BYTES:
        raise InvalidKeyError(f"index key must be {KEY_BYTES} bytes")
    message = kind.encode("utf-8") + b"\x1f" + normalized_value.encode("utf-8")
    return hmac.new(index_key, message, hashlib.sha256).digest()


def masked_fragment(value: str, keep: int = 4) -> str:
    """The display form stored next to the ciphertext: at most eight asterisks and the last
    ``keep`` characters. A value too short to hide anything is masked completely, because a
    suffix of a short value is the whole value."""

    if len(value) <= keep + 1:
        return "*" * max(len(value), 4)
    return "*" * min(len(value) - keep, 8) + value[-keep:]
