"""``ObjectStoragePort`` over S3 with SSE-KMS (V2 task 12.1, P5-REQ-073 criterion 2).

* Every write requires ``ServerSideEncryption=aws:kms`` with the configured key and an S3 Bucket
  Key, sends a SHA-256 checksum, and checks the response: a bucket policy that silently strips
  encryption is refused rather than trusted.
* Object keys are ``<s3_key_prefix><key>`` where ``key`` is the port's validated,
  content-addressed key (``cv/{tenant}/{candidate}/{sha256}``): identifiers only, no file names
  or candidate data.
* ``ExpectedBucketOwner`` is sent on every request when configured, so a bucket name deleted and
  re-created in another account is never written to.
* ``delete`` is idempotent (S3 answers a delete of an absent key with success). With versioning on
  it adds a delete marker; expiring noncurrent versions is a bucket lifecycle rule.
* Readiness is ``HeadBucket``: no object is read or written.

boto3 is synchronous, so every call runs in a worker thread.
"""

from __future__ import annotations

from typing import Any

from hiring_platform.cv.storage import ObjectNotFoundError, validate_key
from hiring_platform.managed.aws.clients import (
    AWS_ERRORS,
    call,
    error_code,
    is_not_found,
    readiness_failure,
)

SSE_KMS = "aws:kms"
# Error codes meaning "this object does not exist" (not "this bucket does not exist").
ABSENT_OBJECT_CODES = frozenset({"NoSuchKey", "404"})


class ObjectStorageUnavailableError(RuntimeError):
    """S3 did not complete the request. Retryable; the message names no key."""


class S3ObjectStorage:
    adapter_name = "s3-sse-kms"
    readiness_capability = "object_storage.head_bucket"

    def __init__(
        self,
        *,
        client: Any,
        bucket: str,
        kms_key_id: str,
        key_prefix: str = "",
        expected_bucket_owner: str | None = None,
    ) -> None:
        if not bucket.strip() or not kms_key_id.strip():
            raise ValueError("an S3 bucket and an SSE-KMS key are required")
        self._client = client
        self._bucket = bucket
        self._kms_key_id = kms_key_id
        self._prefix = key_prefix
        self._owner: dict[str, str] = (
            {"ExpectedBucketOwner": expected_bucket_owner} if expected_bucket_owner else {}
        )

    async def put(self, key: str, content: bytes, content_type: str) -> None:
        try:
            response = await call(
                self._client.put_object,
                Bucket=self._bucket,
                Key=self._key(key),
                Body=bytes(content),
                ContentType=content_type,
                ServerSideEncryption=SSE_KMS,
                SSEKMSKeyId=self._kms_key_id,
                BucketKeyEnabled=True,
                ChecksumAlgorithm="SHA256",
                **self._owner,
            )
        except AWS_ERRORS as exc:
            raise ObjectStorageUnavailableError("the object could not be stored") from exc
        if response.get("ServerSideEncryption") != SSE_KMS:
            raise ObjectStorageUnavailableError("the object was not stored with SSE-KMS")

    async def get(self, key: str) -> bytes:
        storage_key = self._key(key)
        try:
            return await call(self._read, key=storage_key)
        except AWS_ERRORS as exc:
            if is_not_found(exc):
                raise ObjectNotFoundError(key) from exc
            raise ObjectStorageUnavailableError("the stored object is unavailable") from exc

    async def delete(self, key: str) -> None:
        try:
            await call(
                self._client.delete_object, Bucket=self._bucket, Key=self._key(key), **self._owner
            )
        except AWS_ERRORS as exc:
            # S3 answers a delete of an absent key with 204; S3-compatible stores may answer
            # NoSuchKey/404 instead. Either way the object is gone. A missing bucket is not.
            if error_code(exc) in ABSENT_OBJECT_CODES:
                return
            raise ObjectStorageUnavailableError("the object could not be deleted") from exc

    def probe(self) -> None:
        """Synchronous readiness: ``HeadBucket``."""

        try:
            self._client.head_bucket(Bucket=self._bucket, **self._owner)
        except AWS_ERRORS as exc:
            raise readiness_failure(exc, what="object bucket") from exc

    async def readiness_check(self) -> None:
        await call(self.probe)

    def _read(self, *, key: str) -> bytes:
        # Runs in the worker thread: reading the streaming body blocks too.
        response = self._client.get_object(
            Bucket=self._bucket, Key=key, ChecksumMode="ENABLED", **self._owner
        )
        body = response["Body"]
        try:
            data = body.read()
        finally:
            body.close()
        if not isinstance(data, bytes):
            raise ObjectStorageUnavailableError("the stored object is unavailable")
        return data

    def _key(self, key: str) -> str:
        return f"{self._prefix}{validate_key(key)}"

    def __repr__(self) -> str:
        return "S3ObjectStorage(bucket=[CONFIGURED])"
