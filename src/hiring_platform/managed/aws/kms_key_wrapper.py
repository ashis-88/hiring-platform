"""Tenant-key wrapping with AWS KMS (V2 task 12.1, P5-REQ-073 criterion 2).

This is the managed adapter for the ``KeyWrapperPort`` that V2 task 12 defines in
``hiring_platform.protection.keys``: ``name``, ``async wrap(plaintext, context)``,
``async unwrap(wrapped, context)`` and a side-effect-free ``probe()``. It matches that port
structurally, so ``require_key_wrapper``/``validate_key_wrapper`` accept it as an injected
wrapper. ``KmsKeyUnwrapError`` subclasses task 12's ``KeyUnwrapError``.
The ``context`` is task 12's ``WrapContext`` (``tenant_id``, ``purpose``); anything with those two
string attributes works.

* ``wrap`` calls KMS ``Encrypt`` on the 32-byte tenant key with the current KMS key. ``unwrap``
  calls ``Decrypt`` with the ``KeyId`` the blob names, after checking that key is the current one
  or listed in ``kms_previous_key_ids``. A blob naming any other key, including one an attacker
  controls, is refused without calling KMS.
* The KMS encryption context is ``{service, purpose, tenant_id}``. It is authenticated by KMS, so
  a wrapped key copied into another tenant's row, or a data key presented as an index key, does
  not decrypt. The tenant id shows in CloudTrail, which is intended: it is an identifier, not
  personal data.
* The stored value is ``b"\\x01" + len(key_id) + key_id + CiphertextBlob``. Recording the key id
  lets a KMS key be replaced (new ``kms_key_id``, old one in ``kms_previous_key_ids``) while rows
  wrapped by the old key still unwrap; re-wrapping them is task 12's key rotation.
* ``probe`` is ``DescribeKey``: the key exists, is enabled and is a symmetric
  ``ENCRYPT_DECRYPT`` key. It performs no cryptographic operation.

Rows wrapped by task 12's ``LocalKekWrapper`` (``local-kek``) do not unwrap here; moving a database
from the local KEK to KMS needs a re-wrap of ``tenant_data_keys`` (task 12,
``docs/data-protection.md``).
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import Any, Protocol

from hiring_platform.managed.aws.clients import AWS_ERRORS, call, readiness_failure
from hiring_platform.protection.keys import KeyUnwrapError
from hiring_platform.readiness import ReadinessFailure, ReadinessFailureCode

WRAPPER_NAME = "aws-kms"
SERVICE_CONTEXT = "hiring-platform"
FORMAT_VERSION = 1
KEY_BYTES = 32
MAX_KEY_ID_BYTES = 255


class WrapContextLike(Protocol):
    """What task 12's ``WrapContext`` provides."""

    @property
    def tenant_id(self) -> str: ...

    @property
    def purpose(self) -> str: ...


class KmsKeyWrapError(RuntimeError):
    """KMS could not wrap the key. Retryable; the message names no key material."""


class KmsKeyUnwrapError(KeyUnwrapError):
    """A wrapped key could not be unwrapped: wrong key, wrong tenant or purpose, tampered, or KMS
    unavailable. A task 12 ``KeyUnwrapError``; the message names no key material."""


def encryption_context(context: WrapContextLike) -> dict[str, str]:
    tenant_id = str(context.tenant_id)
    purpose = str(context.purpose)
    if not tenant_id or purpose not in {"data", "index"}:
        raise KmsKeyWrapError("the wrap context needs a tenant id and a data or index purpose")
    return {
        "service": SERVICE_CONTEXT,
        "purpose": f"tenant-{purpose}-key",
        "tenant_id": tenant_id,
    }


def encode_wrapped(key_id: str, blob: bytes) -> bytes:
    encoded = key_id.encode("ascii")
    if not 1 <= len(encoded) <= MAX_KEY_ID_BYTES:
        raise KmsKeyWrapError("the KMS key id does not fit the wrapped-key format")
    return bytes([FORMAT_VERSION, len(encoded)]) + encoded + blob


def decode_wrapped(wrapped: bytes) -> tuple[str, bytes]:
    if len(wrapped) < 3 or wrapped[0] != FORMAT_VERSION:
        raise KmsKeyUnwrapError("the wrapped key is not an aws-kms wrapped key")
    length = wrapped[1]
    if length == 0 or len(wrapped) <= 2 + length:
        raise KmsKeyUnwrapError("the wrapped key is truncated")
    try:
        key_id = wrapped[2 : 2 + length].decode("ascii")
    except UnicodeDecodeError:
        raise KmsKeyUnwrapError("the wrapped key is malformed") from None
    return key_id, bytes(wrapped[2 + length :])


def key_id_of(arn_or_id: str) -> str:
    """``arn:aws:kms:<region>:<account>:key/<id>`` -> ``<id>``; a bare id is unchanged."""

    return arn_or_id.rsplit("/", 1)[-1] if arn_or_id.startswith("arn:") else arn_or_id


class AwsKmsKeyWrapper:
    """``KeyWrapperPort`` over one symmetric KMS key, accepting listed previous keys on unwrap."""

    adapter_name = WRAPPER_NAME
    readiness_capability = "key_wrapper.describe_key"

    def __init__(
        self, *, client: Any, key_id: str, previous_key_ids: Sequence[str] = ()
    ) -> None:
        if not key_id.strip():
            raise ValueError("a KMS key id is required")
        if any(not value.strip() or value.startswith("alias/") for value in previous_key_ids):
            raise ValueError("previous KMS keys must be key ids or key ARNs, not aliases")
        self._client = client
        self._configured_key_id = key_id
        self._previous = frozenset(key_id_of(value) for value in previous_key_ids)
        self._resolved: str | None = None
        self._resolve_lock = threading.Lock()

    @property
    def name(self) -> str:
        return WRAPPER_NAME

    async def wrap(self, plaintext: bytes, context: WrapContextLike) -> bytes:
        if len(plaintext) != KEY_BYTES:
            raise KmsKeyWrapError(f"only {KEY_BYTES}-byte keys are wrapped")
        kms_context = encryption_context(context)
        try:
            key_id = await call(self._current_key_id)
            response = await call(
                self._client.encrypt,
                KeyId=key_id,
                Plaintext=bytes(plaintext),
                EncryptionContext=kms_context,
                EncryptionAlgorithm="SYMMETRIC_DEFAULT",
            )
        except AWS_ERRORS as exc:
            raise KmsKeyWrapError("the key service did not wrap the key") from exc
        blob = response.get("CiphertextBlob")
        if not isinstance(blob, bytes) or not blob:
            raise KmsKeyWrapError("the key service returned no wrapped key")
        if key_id_of(str(response.get("KeyId", ""))) != key_id:
            raise KmsKeyWrapError("the key service wrapped under an unexpected key")
        return encode_wrapped(key_id, blob)

    async def unwrap(self, wrapped: bytes, context: WrapContextLike) -> bytes:
        key_id, blob = decode_wrapped(bytes(wrapped))
        try:
            kms_context = encryption_context(context)
        except KmsKeyWrapError:
            raise KmsKeyUnwrapError("the wrap context is invalid") from None
        try:
            current = await call(self._current_key_id)
        except (KmsKeyWrapError, *AWS_ERRORS) as exc:
            raise KmsKeyUnwrapError("the key service is unavailable") from exc
        if key_id != current and key_id not in self._previous:
            raise KmsKeyUnwrapError("the wrapped key names a key this service does not accept")
        try:
            response = await call(
                self._client.decrypt,
                KeyId=key_id,
                CiphertextBlob=blob,
                EncryptionContext=kms_context,
                EncryptionAlgorithm="SYMMETRIC_DEFAULT",
            )
        except AWS_ERRORS as exc:
            raise KmsKeyUnwrapError("the wrapped key could not be unwrapped") from exc
        plaintext = response.get("Plaintext")
        if not isinstance(plaintext, bytes) or len(plaintext) != KEY_BYTES:
            raise KmsKeyUnwrapError("the unwrapped key has the wrong size")
        if key_id_of(str(response.get("KeyId", ""))) != key_id:
            raise KmsKeyUnwrapError("the key service unwrapped under an unexpected key")
        return plaintext

    def probe(self) -> None:
        """``DescribeKey`` on the configured key. Blocking; no cryptographic operation."""

        try:
            response = self._client.describe_key(KeyId=self._configured_key_id)
        except AWS_ERRORS as exc:
            raise readiness_failure(exc, what="kms key") from exc
        metadata = response.get("KeyMetadata") or {}
        if metadata.get("KeyState") != "Enabled" or metadata.get("KeyUsage") != "ENCRYPT_DECRYPT":
            raise ReadinessFailure(
                ReadinessFailureCode.MISCONFIGURED, "kms key is not an enabled ENCRYPT_DECRYPT key"
            )
        if metadata.get("KeySpec", "SYMMETRIC_DEFAULT") != "SYMMETRIC_DEFAULT":
            raise ReadinessFailure(ReadinessFailureCode.MISCONFIGURED, "kms key is not symmetric")

    async def readiness_check(self) -> None:
        await call(self.probe)

    def _current_key_id(self) -> str:
        """The configured key (an alias, ARN or id) resolved to its key id once. Blocking."""

        if self._resolved is not None:
            return self._resolved
        with self._resolve_lock:
            if self._resolved is None:
                response = self._client.describe_key(KeyId=self._configured_key_id)
                resolved = str((response.get("KeyMetadata") or {}).get("KeyId", ""))
                if not resolved or len(resolved.encode("ascii")) > MAX_KEY_ID_BYTES:
                    raise KmsKeyWrapError("the KMS key could not be resolved")
                self._resolved = resolved
            return self._resolved

    def __repr__(self) -> str:
        return "AwsKmsKeyWrapper(key=[CONFIGURED])"
