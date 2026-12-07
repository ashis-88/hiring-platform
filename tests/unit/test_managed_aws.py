"""Managed AWS adapters against in-memory fakes of the boto3 clients (V2 task 12.1).

No network: each fake implements the handful of client methods the adapter calls and raises
``botocore`` ``ClientError`` the way the real client does.
"""

from dataclasses import dataclass
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from hiring_platform.cv.storage import ObjectNotFoundError
from hiring_platform.managed.aws.kms_key_wrapper import (
    AwsKmsKeyWrapper,
    KmsKeyUnwrapError,
    KmsKeyWrapError,
    decode_wrapped,
)
from hiring_platform.managed.aws.s3_object_storage import (
    ObjectStorageUnavailableError,
    S3ObjectStorage,
)
from hiring_platform.managed.aws.secrets_manager import (
    AwsSecretsManagerProvider,
    SecretProviderUnavailableError,
)
from hiring_platform.readiness import ReadinessFailure, ReadinessFailureCode
from hiring_platform.security.secrets import SecretNotFoundError


def client_error(code: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "provider text"}}, operation)


# ---- Secrets Manager -------------------------------------------------------------------------


class FakeSecretsManager:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.metadata: dict[str, dict[str, Any]] = {}
        self.fail_with: Exception | None = None
        self.reads: list[str] = []
        self.described: list[str] = []

    def get_secret_value(self, *, SecretId: str, VersionStage: str) -> dict[str, Any]:  # noqa: N803
        assert VersionStage == "AWSCURRENT"
        self.reads.append(SecretId)
        if self.fail_with is not None:
            raise self.fail_with
        if SecretId not in self.values:
            raise client_error("ResourceNotFoundException", "GetSecretValue")
        return {"SecretString": self.values[SecretId]}

    def describe_secret(self, *, SecretId: str) -> dict[str, Any]:  # noqa: N803
        self.described.append(SecretId)
        if SecretId not in self.metadata:
            raise client_error("ResourceNotFoundException", "DescribeSecret")
        return self.metadata[SecretId]


@dataclass
class Clock:
    now: float = 0.0

    def __call__(self) -> float:
        return self.now


def provider(client: FakeSecretsManager, clock: Clock, **kwargs: Any) -> AwsSecretsManagerProvider:
    return AwsSecretsManagerProvider(
        client=client,
        name_prefix="hp/prod/",
        cache_ttl_seconds=300,
        max_stale_seconds=900,
        clock=clock,
        **kwargs,
    )


def test_secrets_are_read_with_the_prefix_and_cached() -> None:
    client, clock = FakeSecretsManager(), Clock()
    client.values["hp/prod/outreach-api-token"] = "v1"
    secrets = provider(client, clock)
    assert secrets.get("outreach-api-token").reveal() == "v1"
    assert secrets.get("outreach-api-token").reveal() == "v1"
    assert client.reads == ["hp/prod/outreach-api-token"]


def test_rotation_is_picked_up_after_the_ttl_or_on_invalidate() -> None:
    client, clock = FakeSecretsManager(), Clock()
    client.values["hp/prod/novu-api-key"] = "old"
    secrets = provider(client, clock)
    assert secrets.get("novu-api-key").reveal() == "old"
    client.values["hp/prod/novu-api-key"] = "new"
    secrets.invalidate("novu-api-key")
    assert secrets.get("novu-api-key").reveal() == "new"
    client.values["hp/prod/novu-api-key"] = "newer"
    clock.now = 301
    assert secrets.get("novu-api-key").reveal() == "newer"


def test_transient_failures_serve_a_bounded_stale_value() -> None:
    client, clock = FakeSecretsManager(), Clock()
    client.values["hp/prod/token"] = "cached"
    secrets = provider(client, clock)
    secrets.get("token")
    client.fail_with = client_error("ThrottlingException", "GetSecretValue")
    clock.now = 600
    assert secrets.get("token").reveal() == "cached"
    clock.now = 1300
    with pytest.raises(SecretProviderUnavailableError):
        secrets.get("token")


def test_a_deleted_secret_is_never_served_stale() -> None:
    client, clock = FakeSecretsManager(), Clock()
    client.values["hp/prod/token"] = "cached"
    secrets = provider(client, clock)
    secrets.get("token")
    del client.values["hp/prod/token"]
    clock.now = 301
    with pytest.raises(SecretNotFoundError):
        secrets.get("token")


def test_access_denied_reads_as_not_found_without_the_provider_message() -> None:
    client, clock = FakeSecretsManager(), Clock()
    client.fail_with = client_error("AccessDeniedException", "GetSecretValue")
    with pytest.raises(SecretNotFoundError) as raised:
        provider(client, clock).get("token")
    assert "provider text" not in str(raised.value)


def test_secret_probe_describes_declared_names_and_never_reads_values() -> None:
    client, clock = FakeSecretsManager(), Clock()
    client.metadata["hp/prod/novu-api-key"] = {"VersionIdsToStages": {"v1": ["AWSCURRENT"]}}
    secrets = provider(client, clock, declared_names=["novu-api-key"])
    secrets.probe()
    assert client.described == ["hp/prod/novu-api-key"]
    assert client.reads == []


@pytest.mark.parametrize(
    ("metadata", "code"),
    [
        ({"DeletedDate": "2026-01-01", "VersionIdsToStages": {"v": ["AWSCURRENT"]}}, "not_found"),
        ({"VersionIdsToStages": {"v": ["AWSPENDING"]}}, "misconfigured"),
    ],
)
def test_secret_probe_rejects_unusable_secrets(metadata: dict[str, Any], code: str) -> None:
    client, clock = FakeSecretsManager(), Clock()
    client.metadata["hp/prod/novu-api-key"] = metadata
    secrets = provider(client, clock, declared_names=["novu-api-key"])
    with pytest.raises(ReadinessFailure) as raised:
        secrets.probe()
    assert raised.value.code == ReadinessFailureCode(code)


def test_secret_probe_maps_a_missing_secret_to_not_found() -> None:
    client, clock = FakeSecretsManager(), Clock()
    with pytest.raises(ReadinessFailure) as raised:
        provider(client, clock, declared_names=["absent"]).probe()
    assert raised.value.code is ReadinessFailureCode.NOT_FOUND
    assert "provider text" not in raised.value.detail


# ---- S3 --------------------------------------------------------------------------------------


class Body:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.closed = False

    def read(self) -> bytes:
        return self.data

    def close(self) -> None:
        self.closed = True


class FakeS3:
    def __init__(self, *, strip_encryption: bool = False) -> None:
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.strip_encryption = strip_encryption
        self.unreachable = False

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("put_object", kwargs))
        self.objects[kwargs["Key"]] = kwargs["Body"]
        return {} if self.strip_encryption else {"ServerSideEncryption": "aws:kms"}

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("get_object", kwargs))
        if kwargs["Key"] not in self.objects:
            raise client_error("NoSuchKey", "GetObject")
        return {"Body": Body(self.objects[kwargs["Key"]])}

    def delete_object(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("delete_object", kwargs))
        self.objects.pop(kwargs["Key"], None)
        return {}

    def head_bucket(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("head_bucket", kwargs))
        if self.unreachable:
            raise EndpointConnectionError(endpoint_url="https://s3.example")
        return {}


def storage(client: FakeS3) -> S3ObjectStorage:
    return S3ObjectStorage(
        client=client,
        bucket="hp-objects",
        kms_key_id="alias/hp-objects",
        key_prefix="hiring/",
        expected_bucket_owner="123456789012",
    )


KEY = "cv/11111111-1111-4111-8111-111111111111/22222222-2222-4222-8222-222222222222/" + "a" * 64


async def test_put_requires_sse_kms_and_round_trips() -> None:
    client = FakeS3()
    store = storage(client)
    await store.put(KEY, b"%PDF-1.7", "application/pdf")
    name, kwargs = client.calls[0]
    assert name == "put_object"
    assert kwargs["Key"] == f"hiring/{KEY}"
    assert kwargs["ServerSideEncryption"] == "aws:kms"
    assert kwargs["SSEKMSKeyId"] == "alias/hp-objects"
    assert kwargs["BucketKeyEnabled"] is True
    assert kwargs["ChecksumAlgorithm"] == "SHA256"
    assert kwargs["ExpectedBucketOwner"] == "123456789012"
    assert await store.get(KEY) == b"%PDF-1.7"


async def test_a_put_stored_without_sse_kms_is_refused() -> None:
    with pytest.raises(ObjectStorageUnavailableError):
        await storage(FakeS3(strip_encryption=True)).put(KEY, b"x", "application/pdf")


async def test_missing_objects_raise_object_not_found() -> None:
    with pytest.raises(ObjectNotFoundError):
        await storage(FakeS3()).get(KEY)


async def test_delete_is_idempotent() -> None:
    client = FakeS3()
    store = storage(client)
    await store.put(KEY, b"x", "application/pdf")
    await store.delete(KEY)
    await store.delete(KEY)
    assert client.objects == {}
    with pytest.raises(ObjectNotFoundError):
        await store.get(KEY)


class NoSuchKeyOnDeleteS3(FakeS3):
    """An S3-compatible store that answers a delete of an absent key with NoSuchKey."""

    def __init__(self, code: str) -> None:
        super().__init__()
        self.code = code

    def delete_object(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("delete_object", kwargs))
        raise client_error(self.code, "DeleteObject")


@pytest.mark.parametrize("code", ["NoSuchKey", "404"])
async def test_delete_of_an_absent_key_reported_as_missing_succeeds(code: str) -> None:
    await storage(NoSuchKeyOnDeleteS3(code)).delete(KEY)


async def test_delete_into_a_missing_bucket_fails() -> None:
    with pytest.raises(ObjectStorageUnavailableError):
        await storage(NoSuchKeyOnDeleteS3("NoSuchBucket")).delete(KEY)


async def test_invalid_keys_are_refused_before_any_call() -> None:
    client = FakeS3()
    with pytest.raises(ValueError):
        await storage(client).delete("../escape")
    assert client.calls == []


async def test_bucket_probe_is_head_bucket_and_maps_failures() -> None:
    client = FakeS3()
    store = storage(client)
    await store.readiness_check()
    assert [name for name, _ in client.calls] == ["head_bucket"]
    client.unreachable = True
    with pytest.raises(ReadinessFailure) as raised:
        await store.readiness_check()
    assert raised.value.code is ReadinessFailureCode.UNREACHABLE
    assert "hp-objects" not in repr(store)


# ---- KMS key wrapper -------------------------------------------------------------------------


@dataclass(frozen=True)
class Context:
    """Shaped like V2 task 12's ``protection.keys.WrapContext``."""

    tenant_id: str
    purpose: str


TENANT_A = "11111111-1111-4111-8111-111111111111"
TENANT_B = "22222222-2222-4222-8222-222222222222"
CURRENT_ID = "1234abcd-12ab-34cd-56ef-1234567890ab"
PREVIOUS_ID = "0000aaaa-00aa-00aa-00aa-000000000000"


class FakeKms:
    def __init__(self) -> None:
        self.state = "Enabled"
        self.counter = 0
        self.blobs: dict[bytes, tuple[str, dict[str, str], bytes]] = {}
        self.calls: list[str] = []

    def _arn(self, key_id: str) -> str:
        return f"arn:aws:kms:ap-south-1:123456789012:key/{key_id}"

    def describe_key(self, *, KeyId: str) -> dict[str, Any]:  # noqa: N803
        self.calls.append("describe_key")
        return {
            "KeyMetadata": {
                "KeyId": CURRENT_ID,
                "KeyState": self.state,
                "KeyUsage": "ENCRYPT_DECRYPT",
                "KeySpec": "SYMMETRIC_DEFAULT",
            }
        }

    def encrypt(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("encrypt")
        self.counter += 1
        blob = f"blob-{self.counter}".encode()
        self.blobs[blob] = (kwargs["KeyId"], dict(kwargs["EncryptionContext"]), kwargs["Plaintext"])
        return {"CiphertextBlob": blob, "KeyId": self._arn(kwargs["KeyId"])}

    def decrypt(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("decrypt")
        stored = self.blobs.get(kwargs["CiphertextBlob"])
        if stored is None or stored[0] != kwargs["KeyId"] or stored[1] != kwargs[
            "EncryptionContext"
        ]:
            raise client_error("InvalidCiphertextException", "Decrypt")
        return {"Plaintext": stored[2], "KeyId": self._arn(stored[0])}


def wrapper(kms: FakeKms) -> AwsKmsKeyWrapper:
    return AwsKmsKeyWrapper(
        client=kms, key_id="alias/hp-tenant-keys", previous_key_ids=[PREVIOUS_ID]
    )


async def test_wrap_and_unwrap_round_trip_bound_to_tenant_and_purpose() -> None:
    kms = FakeKms()
    keys = wrapper(kms)
    plaintext = bytes(range(32))
    wrapped = await keys.wrap(plaintext, Context(TENANT_A, "data"))
    assert plaintext not in wrapped
    assert decode_wrapped(wrapped)[0] == CURRENT_ID
    assert await keys.unwrap(wrapped, Context(TENANT_A, "data")) == plaintext
    stored_context = next(iter(kms.blobs.values()))[1]
    assert stored_context == {
        "service": "hiring-platform",
        "purpose": "tenant-data-key",
        "tenant_id": TENANT_A,
    }
    # The alias is resolved once, not on every operation.
    assert kms.calls.count("describe_key") == 1


@pytest.mark.parametrize("context", [Context(TENANT_B, "data"), Context(TENANT_A, "index")])
async def test_a_wrapped_key_does_not_unwrap_under_another_context(context: Context) -> None:
    keys = wrapper(FakeKms())
    wrapped = await keys.wrap(bytes(32), Context(TENANT_A, "data"))
    with pytest.raises(KmsKeyUnwrapError):
        await keys.unwrap(wrapped, context)


async def test_blobs_naming_an_unlisted_key_are_refused_without_calling_kms() -> None:
    kms = FakeKms()
    keys = wrapper(kms)
    foreign_id = b"attacker-key"
    forged = bytes([1, len(foreign_id)]) + foreign_id + b"blob"
    with pytest.raises(KmsKeyUnwrapError):
        await keys.unwrap(forged, Context(TENANT_A, "data"))
    assert "decrypt" not in kms.calls


async def test_blobs_of_a_listed_previous_key_still_unwrap() -> None:
    kms = FakeKms()
    keys = wrapper(kms)
    kms.blobs[b"old"] = (
        PREVIOUS_ID,
        {"service": "hiring-platform", "purpose": "tenant-index-key", "tenant_id": TENANT_A},
        b"k" * 32,
    )
    wrapped = bytes([1, len(PREVIOUS_ID)]) + PREVIOUS_ID.encode() + b"old"
    assert await keys.unwrap(wrapped, Context(TENANT_A, "index")) == b"k" * 32


@pytest.mark.parametrize("wrapped", [b"", b"\x02\x01ab", b"\x01\x05ab", b"\x01\x00blob"])
async def test_malformed_wrapped_keys_are_refused(wrapped: bytes) -> None:
    with pytest.raises(KmsKeyUnwrapError):
        await wrapper(FakeKms()).unwrap(wrapped, Context(TENANT_A, "data"))


async def test_only_32_byte_keys_are_wrapped() -> None:
    with pytest.raises(KmsKeyWrapError):
        await wrapper(FakeKms()).wrap(b"short", Context(TENANT_A, "data"))


def test_kms_probe_is_describe_key_only() -> None:
    kms = FakeKms()
    keys = wrapper(kms)
    keys.probe()
    assert kms.calls == ["describe_key"]
    kms.state = "Disabled"
    with pytest.raises(ReadinessFailure) as raised:
        keys.probe()
    assert raised.value.code is ReadinessFailureCode.MISCONFIGURED


def test_kms_wrapper_matches_the_task_12_port_shape() -> None:
    keys = wrapper(FakeKms())
    assert keys.name == "aws-kms"
    assert 1 <= len(keys.name) <= 64
    for method in ("wrap", "unwrap", "probe"):
        assert callable(getattr(keys, method))
    assert "alias" not in repr(keys)


def test_previous_keys_must_not_be_aliases() -> None:
    with pytest.raises(ValueError):
        AwsKmsKeyWrapper(client=FakeKms(), key_id="alias/x", previous_key_ids=["alias/old"])
