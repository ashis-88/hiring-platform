"""Envelope encryption, blind indexes, key wrapping and the protected-field helpers (V2 task 12).

Pure: no database. The database-backed behaviour is in tests/integration/test_data_protection.py.
"""

import base64
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from hiring_platform.config import Settings
from hiring_platform.cv.storage import InMemoryObjectStorage, LocalFilesystemObjectStorage
from hiring_platform.persistence.models import CandidateContact, CandidateCV, RawSourceRecord
from hiring_platform.privacy.purge import PurgeCounts
from hiring_platform.protection.cipher import (
    TenantCipher,
    UnknownKeyVersionError,
    contact_context,
    raw_payload_context,
    report_context,
)
from hiring_platform.protection.envelope import (
    DecryptionError,
    InvalidKeyError,
    KeyMaterial,
    associated_data,
    blind_index,
    masked_fragment,
    new_key,
    open_sealed,
    payload_version,
    seal,
)
from hiring_platform.protection.fields import (
    ProtectedDataUnavailableError,
    contact_columns,
    contact_masked,
    contact_value,
    is_sealed_object,
    open_object,
    protect_interview_values,
    raw_payload,
    raw_payload_columns,
    seal_object,
    sealed_cv_key,
)
from hiring_platform.protection.keys import (
    KeyConfigurationError,
    KeyUnwrapError,
    LocalKekWrapper,
    WrapContext,
    decode_kek,
    require_key_wrapper,
    validate_key_wrapper,
)
from hiring_platform.protection.objects import put_sealed_cv, read_cv
from hiring_platform.security.secrets import SecretValue

TENANT = UUID("22222222-2222-4222-8222-222222222222")
OTHER_TENANT = UUID("33333333-3333-4333-8333-333333333333")


def material(version: int = 1, *, index_key: bytes | None = None) -> KeyMaterial:
    return KeyMaterial(version=version, data_key=new_key(), index_key=index_key or new_key())


def cipher_with(*versions: KeyMaterial, tenant: UUID = TENANT) -> TenantCipher:
    current = max(versions, key=lambda m: m.version)
    return TenantCipher(
        tenant_id=tenant, current=current, materials={m.version: m for m in versions}
    )


class FixedSecrets:
    def __init__(self, value: str) -> None:
        self.value = value

    def get(self, name: str) -> SecretValue:
        return SecretValue(self.value)

    def probe(self) -> None:
        return None


KEK = base64.b64encode(b"k" * 32).decode("ascii")


# ----- envelope -----


def test_seal_round_trips_and_names_its_version() -> None:
    keys = material(3)
    aad = associated_data(str(TENANT), "candidate_contacts.value:1")
    sealed = seal(b"asha@example.in", keys, aad)
    assert payload_version(sealed) == 3
    assert b"asha" not in sealed
    assert open_sealed(sealed, keys, aad) == b"asha@example.in"


def test_sealing_is_randomized() -> None:
    keys = material()
    aad = associated_data(str(TENANT), "c")
    assert seal(b"same", keys, aad) != seal(b"same", keys, aad)


@pytest.mark.parametrize(
    "aad",
    [
        associated_data(str(TENANT), "candidate_contacts.value:2"),
        associated_data(str(OTHER_TENANT), "candidate_contacts.value:1"),
    ],
)
def test_a_value_moved_to_another_row_or_tenant_does_not_open(aad: bytes) -> None:
    keys = material()
    sealed = seal(b"secret", keys, associated_data(str(TENANT), "candidate_contacts.value:1"))
    with pytest.raises(DecryptionError):
        open_sealed(sealed, keys, aad)


def test_tampering_truncation_and_wrong_key_fail_alike() -> None:
    keys = material()
    aad = associated_data(str(TENANT), "c")
    sealed = bytearray(seal(b"secret value", keys, aad))
    sealed[-1] ^= 0x01
    for broken in (bytes(sealed), bytes(sealed[:20]), b""):
        with pytest.raises(DecryptionError) as raised:
            open_sealed(broken, keys, aad)
        assert str(raised.value) == "the value could not be decrypted"
    with pytest.raises(DecryptionError):
        open_sealed(seal(b"x", keys, aad), material(), aad)


def test_key_material_never_shows_its_bytes() -> None:
    keys = material(7)
    assert repr(keys) == "KeyMaterial(version=7, ****)"
    assert keys.data_key.hex() not in str(keys)


@pytest.mark.parametrize(("data", "index"), [(b"short", b"i" * 32), (b"d" * 32, b"")])
def test_key_material_requires_32_byte_keys(data: bytes, index: bytes) -> None:
    with pytest.raises(InvalidKeyError):
        KeyMaterial(version=1, data_key=data, index_key=index)


def test_blind_index_is_deterministic_keyed_and_domain_separated() -> None:
    key = new_key()
    first = blind_index(key, "contact:email", "asha@example.in")
    assert first == blind_index(key, "contact:email", "asha@example.in")
    assert len(first) == 32
    assert first != blind_index(new_key(), "contact:email", "asha@example.in")
    assert first != blind_index(key, "contact:phone", "asha@example.in")
    assert first != blind_index(key, "contact:email", "asha@example.com")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("asha@example.in", "********e.in"),
        ("+919845012345", "********2345"),
        ("abcdef", "**cdef"),
        ("abcde", "*****"),
        ("abc", "****"),
    ],
)
def test_masked_fragment(value: str, expected: str) -> None:
    assert masked_fragment(value) == expected


# ----- tenant cipher -----


def test_cipher_opens_every_version_and_seals_with_the_current_one() -> None:
    index_key = new_key()
    old, new = material(1, index_key=index_key), material(2, index_key=index_key)
    before = cipher_with(old)
    sealed_before = before.seal_text("value", context="ctx")
    after = cipher_with(old, new)
    assert after.open_text(sealed_before, context="ctx") == "value"
    assert payload_version(after.seal_text("value", context="ctx")) == 2
    # The index key is carried across versions, so blind indexes survive rotation.
    assert before.contact_index("email", "a@b.in") == after.contact_index("email", "a@b.in")


def test_cipher_refuses_an_unknown_version() -> None:
    sealed = cipher_with(material(5)).seal_text("value", context="ctx")
    with pytest.raises(UnknownKeyVersionError):
        cipher_with(material(1)).open_text(sealed, context="ctx")


def test_ciphers_of_different_tenants_do_not_open_each_other() -> None:
    keys = material()
    sealed = cipher_with(keys).seal_text("value", context="ctx")
    with pytest.raises(DecryptionError):
        cipher_with(keys, tenant=OTHER_TENANT).open_text(sealed, context="ctx")


def test_json_round_trip_and_non_object_rejected() -> None:
    cipher = cipher_with(material())
    assert cipher.open_json(cipher.seal_json({"b": 1, "a": [2]}, context="x"), context="x") == {
        "a": [2],
        "b": 1,
    }
    sealed_list = cipher.seal(b"[1, 2]", context="x")
    with pytest.raises(DecryptionError):
        cipher.open_json(sealed_list, context="x")


# ----- protected fields -----


def test_contact_columns_hold_no_plaintext() -> None:
    cipher = cipher_with(material())
    contact_id = uuid4()
    columns = contact_columns(cipher, contact_id, "email", "asha@example.in")
    assert columns["value_normalized"] is None
    assert b"asha" not in columns["value_ciphertext"]
    assert columns["value_blind_index"] == cipher.contact_index("email", "asha@example.in")
    assert columns["value_masked"] == "********e.in"
    assert columns["value_key_version"] == 1
    row = CandidateContact(id=contact_id, kind="email", **columns)
    assert contact_value(cipher, row) == "asha@example.in"
    assert contact_masked(row) == "********e.in"


def test_legacy_plaintext_contact_is_still_readable() -> None:
    row = CandidateContact(id=uuid4(), kind="phone", value_normalized="+919845012345")
    cipher = cipher_with(material())
    assert contact_value(cipher, row) == "+919845012345"
    assert contact_masked(row) == "********2345"


def test_contact_ciphertext_is_bound_to_its_row() -> None:
    cipher = cipher_with(material())
    columns = contact_columns(cipher, uuid4(), "email", "asha@example.in")
    moved = CandidateContact(id=uuid4(), kind="email", **columns)
    with pytest.raises(DecryptionError):
        contact_value(cipher, moved)


def test_raw_payload_round_trip_and_purged() -> None:
    cipher = cipher_with(material())
    record_id = uuid4()
    columns = raw_payload_columns(cipher, record_id, {"profileId": "NK-1", "email": "x@y.in"})
    row = RawSourceRecord(
        id=record_id,
        payload=None,
        payload_ciphertext=columns["payload_ciphertext"],
        payload_key_version=1,
    )
    assert raw_payload(cipher, row) == {"profileId": "NK-1", "email": "x@y.in"}
    with pytest.raises(DecryptionError):
        cipher.open_json(row.payload_ciphertext or b"", context=raw_payload_context(uuid4()))
    purged = RawSourceRecord(id=record_id, payload=None, payload_ciphertext=None)
    with pytest.raises(ProtectedDataUnavailableError):
        raw_payload(cipher, purged)


def test_interview_values_are_replaced_by_sealed_columns() -> None:
    cipher = cipher_with(material())
    interview_id = uuid4()
    values = protect_interview_values(
        cipher, interview_id, {"state": "completed", "report": {"score": 7}}
    )
    assert values["state"] == "completed"
    assert "report_ciphertext" in values and values["report_key_version"] == 1
    assert "handoff_ciphertext" not in values
    opened = cipher.open_json(values["report_ciphertext"], context=report_context(interview_id))
    assert opened == {"score": 7}


def test_objects_are_sealed_and_bound_to_their_key() -> None:
    cipher = cipher_with(material())
    sealed = seal_object(cipher, "forward/t/a/v1.json", b'{"a":1}')
    assert is_sealed_object(sealed)
    assert open_object(cipher, "forward/t/a/v1.json", sealed, sealed=None) == b'{"a":1}'
    with pytest.raises(DecryptionError):
        open_object(cipher, "forward/t/a/v2.json", sealed, sealed=None)
    # A legacy plaintext object is returned as is, but never where the row says "sealed".
    assert open_object(cipher, "k", b"%PDF-1.4", sealed=None) == b"%PDF-1.4"
    assert open_object(cipher, "k", b"%PDF-1.4", sealed=False) == b"%PDF-1.4"
    with pytest.raises(DecryptionError):
        open_object(cipher, "k", b"%PDF-1.4", sealed=True)


async def test_sealed_cv_round_trip_and_purged_cv() -> None:
    cipher = cipher_with(material())
    storage = InMemoryObjectStorage()
    key = await put_sealed_cv(storage, cipher, "cv/t/c/abc", b"%PDF-1.4 resume")
    assert key == sealed_cv_key("cv/t/c/abc") == "cv/t/c/abc.sealed"
    assert storage.objects[key][0] != b"%PDF-1.4 resume"
    assert storage.objects[key][1] == "application/octet-stream"
    row = CandidateCV(object_key=key, key_version=1, purged_at=None)
    assert await read_cv(storage, cipher, row) == b"%PDF-1.4 resume"
    purged = CandidateCV(object_key=key, key_version=1, purged_at=datetime.now(UTC))
    with pytest.raises(ProtectedDataUnavailableError):
        await read_cv(storage, cipher, purged)


# ----- key wrapping -----


async def test_local_kek_wrapper_round_trip_bound_to_tenant_and_purpose() -> None:
    wrapper = LocalKekWrapper(FixedSecrets(KEK), secret_name="data-kek", environment="test")
    key = new_key()
    wrapped = await wrapper.wrap(key, WrapContext(str(TENANT), "data"))
    assert key not in wrapped
    assert await wrapper.unwrap(wrapped, WrapContext(str(TENANT), "data")) == key
    for context in (WrapContext(str(OTHER_TENANT), "data"), WrapContext(str(TENANT), "index")):
        with pytest.raises(KeyUnwrapError):
            await wrapper.unwrap(wrapped, context)


async def test_a_different_kek_cannot_unwrap() -> None:
    wrapped = await LocalKekWrapper(
        FixedSecrets(KEK), secret_name="data-kek", environment="test"
    ).wrap(new_key(), WrapContext(str(TENANT), "data"))
    other = LocalKekWrapper(
        FixedSecrets(base64.b64encode(b"z" * 32).decode()), secret_name="data-kek",
        environment="test",
    )  # fmt: skip
    with pytest.raises(KeyUnwrapError):
        await other.unwrap(wrapped, WrapContext(str(TENANT), "data"))


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_local_kek_wrapper_is_forbidden_in_production_like_environments(environment: str) -> None:
    with pytest.raises(KeyConfigurationError):
        LocalKekWrapper(
            FixedSecrets(KEK),
            secret_name="data-kek",
            environment=environment,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("value", ["not base64!", base64.b64encode(b"short").decode()])
def test_malformed_kek_is_refused(value: str) -> None:
    with pytest.raises(KeyConfigurationError):
        decode_kek(value)


def test_kek_probe_fails_without_a_valid_key() -> None:
    wrapper = LocalKekWrapper(FixedSecrets("nope"), secret_name="data-kek", environment="test")
    with pytest.raises(KeyConfigurationError):
        wrapper.probe()


def test_injected_backend_without_a_wrapper_fails_closed() -> None:
    with pytest.raises(KeyConfigurationError):
        require_key_wrapper(
            None,
            backend="injected",
            environment="production",
            secrets=FixedSecrets(KEK),
            kek_secret="data-kek",
        )


def test_injected_wrapper_must_match_the_port() -> None:
    with pytest.raises(KeyConfigurationError):
        validate_key_wrapper(object())


def test_kek_secret_name_is_validated() -> None:
    with pytest.raises(ValueError):
        Settings(_env_file=None, data_kek_secret="Not A Name")  # type: ignore[call-arg]


def test_key_wrapper_backend_is_a_local_backend() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert "key_wrapper_backend" in settings.local_backends()


# ----- storage deletion -----


async def test_object_deletion_is_idempotent(tmp_path: Path) -> None:
    memory = InMemoryObjectStorage()
    await memory.put("cv/a/b/c", b"x", "text/plain")
    await memory.delete("cv/a/b/c")
    await memory.delete("cv/a/b/c")
    assert memory.objects == {}
    local = LocalFilesystemObjectStorage(tmp_path, environment="test")
    await local.put("cv/a/b/c", b"x", "text/plain")
    await local.delete("cv/a/b/c")
    await local.delete("cv/a/b/c")
    assert not (tmp_path / "cv/a/b/c").exists()


def test_purge_counts_add_up() -> None:
    counts = PurgeCounts(contacts=2)
    counts.add(PurgeCounts(contacts=1, cvs=3))
    assert counts.total == 6
    assert counts.as_dict()["contacts"] == 3


def test_contact_context_names_the_row() -> None:
    contact_id = uuid4()
    assert contact_context(contact_id) == f"candidate_contacts.value:{contact_id}"
