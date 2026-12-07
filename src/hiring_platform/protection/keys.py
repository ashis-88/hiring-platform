"""Wrapping tenant keys: the seam between this service and a key-management service.

Mirrors AI HRMS ``packages/crypto/src/key-provider.ts``. A :class:`KeyWrapperPort` wraps and unwraps
the per-tenant data and index keys stored in ``tenant_data_keys``. Two adapters follow the
repository's port triad (``delivery-workflow.md``):

- :class:`LocalKekWrapper` reads a 32-byte key-encrypting key (base64) from the secret provider. It
  is the local/test adapter and is refused in staging and production, like every ``local``
  backend.
- ``injected``: the deployment supplies a managed KMS adapter (envelope ``Encrypt``/``Decrypt`` with
  the :class:`WrapContext` as encryption context). Supplying it is production composition work
  (V2 task 12.1); this module only defines and validates the port.

What a KEK outside the database buys: a leaked backup, replica or ``pg_dump`` yields ciphertext and
wrapped keys only. It does not protect against an attacker holding the running application's
environment, and nothing here should be read as claiming more.

Rows wrapped by one adapter do not unwrap under another: moving an existing database from the local
KEK to a KMS needs a re-wrap of ``tenant_data_keys`` (not automated here, see
``docs/data-protection.md``).
"""

import base64
import binascii
import os
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from hiring_platform.domain.enums import PRODUCTION_LIKE_ENVIRONMENTS, Environment
from hiring_platform.protection.envelope import IV_BYTES, KEY_BYTES, TAG_BYTES
from hiring_platform.security.secrets import SecretProviderPort, validate_secret_name

type KeyPurpose = Literal["data", "index"]


class KeyConfigurationError(RuntimeError):
    """The key wrapper is missing, malformed or not allowed in this environment."""


class KeyUnwrapError(Exception):
    """A wrapped key could not be unwrapped (wrong KEK, wrong tenant, or tampered)."""


@dataclass(frozen=True, slots=True)
class WrapContext:
    """What a wrapped key is bound to. A KMS uses it as encryption context; the local wrapper
    uses it as associated data, so a wrapped key copied to another tenant cannot be unwrapped."""

    tenant_id: str
    purpose: KeyPurpose

    def associated_data(self) -> bytes:
        return f"hiring-platform/tenant-key/{self.tenant_id}/{self.purpose}".encode("ascii")


@runtime_checkable
class KeyWrapperPort(Protocol):
    @property
    def name(self) -> str:
        """Adapter name stored with each wrapped key. Never key material."""
        ...

    async def wrap(self, plaintext: bytes, context: WrapContext) -> bytes: ...

    async def unwrap(self, wrapped: bytes, context: WrapContext) -> bytes: ...

    def probe(self) -> None:
        """Raise when the wrapper cannot operate. Must not perform a key operation that has
        side effects on the key service."""
        ...


def validate_key_wrapper(wrapper: object) -> KeyWrapperPort:
    if not isinstance(wrapper, KeyWrapperPort):
        raise KeyConfigurationError("the injected key wrapper does not match KeyWrapperPort")
    name = wrapper.name
    if not isinstance(name, str) or not 1 <= len(name) <= 64:
        raise KeyConfigurationError("a key wrapper name must be 1 to 64 characters")
    return wrapper


def decode_kek(encoded: str) -> bytes:
    try:
        key = base64.b64decode(encoded.strip(), validate=True)
    except (binascii.Error, ValueError):
        raise KeyConfigurationError("the key-encrypting key is not valid base64") from None
    if len(key) != KEY_BYTES:
        raise KeyConfigurationError(
            f"the key-encrypting key must decode to {KEY_BYTES} bytes "
            "(generate one with: openssl rand -base64 32)"
        )
    return key


class LocalKekWrapper:
    """AES-256-GCM key wrapping with a KEK from the secret provider. Local and test only.

    The KEK is read from the secret provider on every operation rather than cached, so a rotated
    secret value is picked up without a restart (unwrapped tenant keys are cached by
    :class:`~hiring_platform.protection.service.DataProtection`, so this is rare). A missing KEK
    fails loudly: generating one would make the process start and then be unable to read anything
    written before.
    """

    name = "local-kek"

    def __init__(
        self, secrets: SecretProviderPort, *, secret_name: str, environment: Environment
    ) -> None:
        if environment in PRODUCTION_LIKE_ENVIRONMENTS:
            raise KeyConfigurationError(
                "the local key-encrypting key is forbidden in this environment; "
                "inject a managed key wrapper"
            )
        self._secrets = secrets
        self._secret_name = validate_secret_name(secret_name)

    def _kek(self) -> bytes:
        return decode_kek(self._secrets.get(self._secret_name).reveal())

    async def wrap(self, plaintext: bytes, context: WrapContext) -> bytes:
        if len(plaintext) != KEY_BYTES:
            raise KeyConfigurationError(f"only {KEY_BYTES}-byte keys are wrapped")
        iv = os.urandom(IV_BYTES)
        sealed = AESGCM(self._kek()).encrypt(iv, plaintext, context.associated_data())
        return iv + sealed

    async def unwrap(self, wrapped: bytes, context: WrapContext) -> bytes:
        if len(wrapped) <= IV_BYTES + TAG_BYTES:
            raise KeyUnwrapError("wrapped key is truncated")
        try:
            key = AESGCM(self._kek()).decrypt(
                wrapped[:IV_BYTES], wrapped[IV_BYTES:], context.associated_data()
            )
        except InvalidTag:
            raise KeyUnwrapError("wrapped key could not be unwrapped") from None
        if len(key) != KEY_BYTES:
            raise KeyUnwrapError("unwrapped key has the wrong size")
        return key

    def probe(self) -> None:
        self._kek()


def require_key_wrapper(
    wrapper: KeyWrapperPort | None,
    *,
    backend: str,
    environment: Environment,
    secrets: SecretProviderPort,
    kek_secret: str,
) -> KeyWrapperPort:
    """Select the configured key wrapper, failing closed."""

    if wrapper is not None:
        return validate_key_wrapper(wrapper)
    if backend == "local":
        return LocalKekWrapper(secrets, secret_name=kek_secret, environment=environment)
    raise KeyConfigurationError(
        f"key_wrapper_backend is {backend!r} but no key wrapper was given "
        "(build the container with composition.build_container)"
    )
