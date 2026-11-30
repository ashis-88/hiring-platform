"""CV content checks (Requirement 7.2).

The type is decided from the bytes, not from the partner's declaration. A file whose declared type
disagrees with its content is rejected rather than reclassified: a mismatch is the signature of a
disguised file, and the Outreach_Service treats the media type as trusted.
"""

import io
import zipfile
from dataclasses import dataclass
from enum import StrEnum

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
TEXT = "text/plain"
ACCEPTED_TYPES = frozenset({PDF, DOCX, TEXT})
MAX_CV_BYTES = 10 * 1024 * 1024
_GENERIC_TYPES = frozenset({"application/octet-stream", "binary/octet-stream", ""})


class CVRejection(StrEnum):
    EMPTY = "empty"
    TOO_LARGE = "too_large"
    UNSUPPORTED_TYPE = "unsupported_type"
    TYPE_MISMATCH = "type_mismatch"
    NOT_FOUND = "not_found"


@dataclass(frozen=True, slots=True)
class CVCheck:
    media_type: str | None
    rejection: CVRejection | None


def sniff(content: bytes) -> str | None:
    if content.startswith(b"%PDF-"):
        return PDF
    if content.startswith(b"PK\x03\x04"):
        try:
            names = zipfile.ZipFile(io.BytesIO(content)).namelist()
        except zipfile.BadZipFile:
            return None
        return DOCX if "word/document.xml" in names else None
    if b"\x00" in content:
        return None
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return TEXT


def check_cv(content: bytes, declared: str | None) -> CVCheck:
    if not content:
        return CVCheck(None, CVRejection.EMPTY)
    if len(content) > MAX_CV_BYTES:
        return CVCheck(None, CVRejection.TOO_LARGE)
    actual = sniff(content)
    normalized = (declared or "").split(";")[0].strip().lower()
    if actual is None:
        # Declared as a CV type but is something else: a disguised file, not merely an odd one.
        if normalized in ACCEPTED_TYPES:
            return CVCheck(None, CVRejection.TYPE_MISMATCH)
        return CVCheck(None, CVRejection.UNSUPPORTED_TYPE)
    if normalized not in _GENERIC_TYPES and normalized != actual:
        return CVCheck(None, CVRejection.TYPE_MISMATCH)
    return CVCheck(actual, None)
