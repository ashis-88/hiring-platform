"""Property 3: phone normalization agrees with E.164 and with the Outreach_Service pattern
(Requirement 5.2)."""

import re

from hypothesis import given

from hiring_platform.ingestion.normalize import normalize_phone
from tests.properties.strategies import indian_mobile, phone_formats

E164 = re.compile(r"^\+[1-9]\d{6,14}$")
OUTREACH_PHONE = re.compile(r"^\+?[0-9][0-9 ()-]{4,24}$")


@given(phone_formats)
def test_retained_phones_are_e164_and_accepted_by_outreach(raw: str) -> None:
    result = normalize_phone(raw)
    if result is not None:
        assert E164.fullmatch(result)
        assert OUTREACH_PHONE.fullmatch(result)
        assert normalize_phone(result) == result


@given(indian_mobile)
def test_every_indian_mobile_format_agrees(number: str) -> None:
    variants = [number, f"+91 {number[:5]} {number[5:]}", f"0{number}", f"+91-{number}"]
    results = {normalize_phone(v) for v in variants}
    assert len(results) == 1
