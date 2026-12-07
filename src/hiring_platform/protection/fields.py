"""Reading and writing the protected columns and objects, including legacy plaintext.

Migration ``0005_data_protection`` adds ciphertext columns next to the original plaintext ones and
makes the plaintext nullable. New writes fill only the ciphertext; the backfill job
(:mod:`hiring_platform.protection.backfill`) encrypts existing rows and clears their plaintext.
Until it finishes, readers accept either form, through the helpers here, so the order of deploy
and backfill does not matter.

Objects (CV files, stored Outreach requests) are sealed with a magic prefix so a reader can tell a
sealed object from a legacy plaintext one. CV rows also record the key version, and a CV row that
says "sealed" never accepts plaintext bytes.

JSON columns are cleared with ``null()`` (SQL NULL), never Python ``None``, which a JSONB column
can store as the JSON value ``null`` and so break the one-form CHECK constraints of 0005.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import null

from hiring_platform.persistence.models import CandidateContact, Interview, RawSourceRecord
from hiring_platform.protection.cipher import (
    TenantCipher,
    contact_context,
    handoff_context,
    object_context,
    raw_payload_context,
    report_context,
)
from hiring_platform.protection.envelope import DecryptionError, masked_fragment

SEALED_OBJECT_MAGIC = b"HPSEAL1\n"
SEALED_CV_SUFFIX = ".sealed"


class ProtectedDataUnavailableError(LookupError):
    """The value was purged by retention or erasure and no longer exists."""


# ----- contacts -----


def contact_columns(
    cipher: TenantCipher, contact_id: UUID, kind: str, value: str
) -> dict[str, Any]:
    """Column values for a contact row: ciphertext, blind index and masked fragment, and no
    plaintext."""

    return {
        "value_normalized": None,
        "value_ciphertext": cipher.seal_text(value, context=contact_context(contact_id)),
        "value_blind_index": cipher.contact_index(kind, value),
        "value_masked": masked_fragment(value),
        "value_key_version": cipher.version,
    }


def contact_value(cipher: TenantCipher, contact: CandidateContact) -> str:
    if contact.value_ciphertext is not None:
        return cipher.open_text(contact.value_ciphertext, context=contact_context(contact.id))
    if contact.value_normalized is not None:
        return contact.value_normalized
    raise ProtectedDataUnavailableError("contact")


def contact_masked(contact: CandidateContact) -> str:
    """The display form. Never decrypts."""

    if contact.value_masked is not None:
        return contact.value_masked
    if contact.value_normalized is not None:
        return masked_fragment(contact.value_normalized)
    return "****"


# ----- raw partner payloads -----


def raw_payload_columns(
    cipher: TenantCipher, record_id: UUID, payload: dict[str, Any]
) -> dict[str, Any]:
    return {
        "payload": null(),
        "payload_ciphertext": cipher.seal_json(payload, context=raw_payload_context(record_id)),
        "payload_key_version": cipher.version,
    }


def raw_payload(cipher: TenantCipher, record: RawSourceRecord) -> dict[str, Any]:
    if record.payload_ciphertext is not None:
        return cipher.open_json(record.payload_ciphertext, context=raw_payload_context(record.id))
    if record.payload is not None:
        return record.payload
    raise ProtectedDataUnavailableError("raw_source_record")


# ----- interview handoff and report -----


def handoff_columns(
    cipher: TenantCipher, interview_id: UUID, handoff: dict[str, Any]
) -> dict[str, Any]:
    return {
        "handoff": null(),
        "handoff_ciphertext": cipher.seal_json(handoff, context=handoff_context(interview_id)),
        "handoff_key_version": cipher.version,
    }


def report_columns(
    cipher: TenantCipher, interview_id: UUID, report: dict[str, Any]
) -> dict[str, Any]:
    return {
        "report": null(),
        "report_ciphertext": cipher.seal_json(report, context=report_context(interview_id)),
        "report_key_version": cipher.version,
    }


def protect_interview_values(
    cipher: TenantCipher, interview_id: UUID, values: dict[str, Any]
) -> dict[str, Any]:
    """Replace plaintext ``handoff``/``report`` entries of an update with their sealed columns."""

    protected = dict(values)
    handoff = protected.pop("handoff", None)
    if handoff is not None:
        protected.update(handoff_columns(cipher, interview_id, handoff))
    report = protected.pop("report", None)
    if report is not None:
        protected.update(report_columns(cipher, interview_id, report))
    return protected


def interview_handoff(cipher: TenantCipher, interview: Interview) -> dict[str, Any] | None:
    """The handoff document, or ``None`` once retention purged it."""

    if interview.handoff_ciphertext is not None:
        return cipher.open_json(
            interview.handoff_ciphertext, context=handoff_context(interview.id)
        )
    return interview.handoff


def interview_report(cipher: TenantCipher, interview: Interview) -> dict[str, Any] | None:
    """The stored report, or ``None`` when there is none (or it was purged)."""

    if interview.report_ciphertext is not None:
        return cipher.open_json(interview.report_ciphertext, context=report_context(interview.id))
    return interview.report


def has_report(interview: Interview) -> bool:
    return interview.report is not None or interview.report_ciphertext is not None


# ----- objects -----


def sealed_cv_key(plain_key: str) -> str:
    return plain_key + SEALED_CV_SUFFIX


def seal_object(cipher: TenantCipher, key: str, content: bytes) -> bytes:
    return SEALED_OBJECT_MAGIC + cipher.seal(content, context=object_context(key))


def is_sealed_object(data: bytes) -> bool:
    return data.startswith(SEALED_OBJECT_MAGIC)


def open_object(cipher: TenantCipher, key: str, data: bytes, *, sealed: bool | None) -> bytes:
    """Open stored object bytes.

    ``sealed=True``: the bytes must be a sealed object (a CV row with a key version).
    ``sealed=False``: a legacy plaintext object, returned as is.
    ``sealed=None``: detect by the magic prefix (stored Outreach requests, which are JSON and so
    can never begin with it).
    """

    if sealed is False:
        return data
    if is_sealed_object(data):
        return cipher.open(data[len(SEALED_OBJECT_MAGIC) :], context=object_context(key))
    if sealed is True:
        raise DecryptionError()
    return data
