import io
import zipfile

import pytest

from hiring_platform.cv.sniff import DOCX, MAX_CV_BYTES, PDF, TEXT, CVRejection, check_cv, sniff
from hiring_platform.cv.storage import InMemoryObjectStorage, validate_key


def docx_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", "<w:document/>")
    return buffer.getvalue()


def other_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("payload.exe", "MZ")
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"%PDF-1.7 resume", PDF),
        (docx_bytes(), DOCX),
        ("Résumé of Priya\n".encode(), TEXT),
        (b"MZ\x90\x00\x03\x00", None),
        (other_zip(), None),
        (b"PK\x03\x04 not a zip", None),
        (b"\xff\xfe\xfa", None),
    ],
)
def test_sniff(content: bytes, expected: str | None) -> None:
    assert sniff(content) == expected


@pytest.mark.parametrize(
    ("content", "declared", "media_type", "rejection"),
    [
        (b"%PDF-1.7", "application/pdf", PDF, None),
        (b"%PDF-1.7", "application/pdf; charset=binary", PDF, None),
        (b"%PDF-1.7", None, PDF, None),
        (b"%PDF-1.7", "application/octet-stream", PDF, None),
        (b"%PDF-1.7", "text/plain", None, CVRejection.TYPE_MISMATCH),
        (b"MZ\x90\x00", "application/pdf", None, CVRejection.TYPE_MISMATCH),
        (b"MZ\x90\x00", "application/x-msdownload", None, CVRejection.UNSUPPORTED_TYPE),
        (b"hello", "application/pdf", None, CVRejection.TYPE_MISMATCH),
        (b"", "application/pdf", None, CVRejection.EMPTY),
        (b"OVERSIZE", "application/pdf", None, CVRejection.TOO_LARGE),
    ],
)
def test_check_cv(
    content: bytes, declared: str | None, media_type: str | None, rejection: CVRejection | None
) -> None:
    if content == b"OVERSIZE":
        content = b"%PDF-" + b"0" * MAX_CV_BYTES
    result = check_cv(content, declared)
    assert (result.media_type, result.rejection) == (media_type, rejection)


@pytest.mark.parametrize("key", ["../etc/passwd", "cv/../../x", "/abs", "UPPER", ""])
def test_object_keys_are_constrained(key: str) -> None:
    with pytest.raises(ValueError):
        validate_key(key)


async def test_in_memory_storage_round_trip() -> None:
    storage = InMemoryObjectStorage()
    await storage.put("cv/a/b/c", b"data", "text/plain")
    assert await storage.get("cv/a/b/c") == b"data"
