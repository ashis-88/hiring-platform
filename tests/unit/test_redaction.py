import json
import logging

from hiring_platform.security.redaction import REDACTED, RedactingJsonFormatter, redact, redact_text


def test_sensitive_keys_are_replaced_recursively() -> None:
    value = {
        "provider": "naukri",
        "candidate": {"full_name": "Priya Sharma", "emailId": "p@example.in", "skills": ["Java"]},
        "headers": {"Authorization": "Bearer hp_abc"},
        "payload": {"anything": 1},
        "count": 3,
    }
    result = redact(value)
    assert result["provider"] == "naukri"
    assert result["count"] == 3
    assert result["candidate"]["full_name"] == REDACTED
    assert result["candidate"]["emailId"] == REDACTED
    assert result["candidate"]["skills"] == ["Java"]
    assert result["headers"]["Authorization"] == REDACTED
    assert result["payload"] == REDACTED


def test_value_shapes_are_masked_in_free_text() -> None:
    text = "contact priya.sharma@example.in or +91 98450 12345 about it"
    masked = redact_text(text)
    assert "example.in" not in masked
    assert "98450" not in masked
    assert "about it" in masked


def test_identifiers_and_timestamps_survive() -> None:
    text = "record 550e8400-e29b-41d4-a716-446655440000 at 2025-01-10T09:30:00Z"
    assert redact_text(text) == text


def test_long_base64_is_masked() -> None:
    assert redact_text("cv=" + "QUJD" * 50) == "cv=" + REDACTED


def test_bytes_are_never_logged() -> None:
    assert redact({"opaque": b"%PDF-1.7"}) == {"opaque": REDACTED}


def test_formatter_redacts_message_and_extras() -> None:
    record = logging.LogRecord(
        "hiring_platform.test", logging.INFO, __file__, 1, "mail %s", ("a@b.co",), None
    )
    record.email = "a@b.co"
    record.provider = "linkedin"
    entry = json.loads(RedactingJsonFormatter().format(record))
    assert entry["message"] == f"mail {REDACTED}"
    assert entry["email"] == REDACTED
    assert entry["provider"] == "linkedin"
    assert entry["level"] == "INFO"
