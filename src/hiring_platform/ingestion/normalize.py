"""Candidate normalization.

``normalize`` maps a ``SourcedCandidateV1`` to a ``SourcedCandidateV1`` in canonical form and is
idempotent: normalizing its own output changes nothing. That property is what lets the pipeline
re-run safely and lets de-duplication compare values directly.

- Emails: syntax-checked (no DNS lookups), lower-cased, de-duplicated. Invalid values are dropped.
- Phones: parsed with India as the default region, kept only when valid, formatted as E.164.
- Experience: reduced to decimal years with two places; see :func:`experience_years`.
- Skills: canonicalized through ``skills-aliases-v1``.
- Notice period: free text such as "30 Days", "2 Months" or "Immediate" becomes days.
"""

import re
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal

import phonenumbers
from email_validator import EmailNotValidError, validate_email

from hiring_platform.ingestion.skills_aliases import canonical_skills
from hiring_platform.sourcing.contract import Position, SourcedCandidateV1, YearsMonths

DEFAULT_PHONE_REGION = "IN"
MAX_EXPERIENCE_YEARS = Decimal(70)
_TWO_PLACES = Decimal("0.01")
_WHITESPACE = re.compile(r"\s+")

_FRESHER = re.compile(r"^\s*(fresher|freshers|no experience|0)\s*$", re.IGNORECASE)
_YEARS = re.compile(r"(\d+(?:\.\d+)?)\s*\+?\s*(?:yrs?|years?|y)\b", re.IGNORECASE)
_MONTHS = re.compile(r"(\d+)\s*(?:mos?|months?|m)\b", re.IGNORECASE)
_BARE_NUMBER = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*\+?\s*$")

_IMMEDIATE = re.compile(r"\b(immediate(ly)?|immediate joiner|serving notice|0 days?)\b", re.I)
_NOTICE = re.compile(r"(\d+)\s*(days?|weeks?|months?)\b", re.IGNORECASE)
_NOTICE_UNIT_DAYS = {"day": 1, "week": 7, "month": 30}


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    collapsed = _WHITESPACE.sub(" ", value).strip()
    return collapsed or None


def _dedupe_casefold(values: Iterable[str]) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = _clean(value)
        if cleaned is None or cleaned.casefold() in seen:
            continue
        seen.add(cleaned.casefold())
        result.append(cleaned)
    return tuple(result)


def normalize_email(value: str) -> str | None:
    try:
        result = validate_email(value.strip(), check_deliverability=False)
    except EmailNotValidError:
        return None
    return result.normalized.lower()


def normalize_phone(value: str, region: str = DEFAULT_PHONE_REGION) -> str | None:
    try:
        number = phonenumbers.parse(value, region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(number):
        return None
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


def _quantize(years: Decimal) -> Decimal | None:
    if years < 0 or years > MAX_EXPERIENCE_YEARS:
        return None
    return years.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


def parse_experience_text(text: str) -> Decimal | None:
    if _FRESHER.match(text):
        return Decimal("0.00")
    bare = _BARE_NUMBER.match(text)
    if bare:
        return _quantize(Decimal(bare.group(1)))
    years = _YEARS.search(text)
    months = _MONTHS.search(text)
    if years is None and months is None:
        return None
    total = Decimal(years.group(1)) if years else Decimal(0)
    if months:
        total += Decimal(int(months.group(1))) / Decimal(12)
    return _quantize(total)


def experience_from_positions(positions: Iterable[Position], today: date) -> Decimal | None:
    """Union of position intervals in whole months, overlaps counted once.

    A position runs from its start month up to, not including, its end month; an open position
    runs to the current month. Positions ending before they start are ignored.
    """

    current = today.year * 12 + (today.month - 1)
    intervals = sorted(
        (p.start.index(), p.end.index() if p.end is not None else current) for p in positions
    )
    total = 0
    run_start: int | None = None
    run_end = 0
    for start, end in intervals:
        if end <= start:
            continue
        if run_start is None or start > run_end:
            if run_start is not None:
                total += run_end - run_start
            run_start, run_end = start, end
        else:
            run_end = max(run_end, end)
    if run_start is None:
        return None
    total += run_end - run_start
    return _quantize(Decimal(total) / Decimal(12))


def experience_years(
    *,
    total: Decimal | None,
    years_months: YearsMonths | None,
    text: str | None,
    positions: Iterable[Position],
    today: date,
) -> Decimal | None:
    if total is not None:
        return _quantize(total)
    if years_months is not None:
        return _quantize(Decimal(years_months.years) + Decimal(years_months.months) / Decimal(12))
    if text is not None:
        parsed = parse_experience_text(text)
        if parsed is not None:
            return parsed
    return experience_from_positions(positions, today)


def parse_notice_period(text: str) -> int | None:
    if _IMMEDIATE.search(text):
        return 0
    match = _NOTICE.search(text)
    if match is None:
        return None
    unit = match.group(2).lower().rstrip("s")
    days = int(match.group(1)) * _NOTICE_UNIT_DAYS[unit]
    return days if days <= 365 else None


def normalize(candidate: SourcedCandidateV1, *, today: date | None = None) -> SourcedCandidateV1:
    reference = today or datetime.now(UTC).date()

    emails = _dedupe_casefold(e for e in map(normalize_email, candidate.emails) if e is not None)
    phones = tuple(dict.fromkeys(p for p in map(normalize_phone, candidate.phones) if p))

    years = experience_years(
        total=candidate.total_experience_years,
        years_months=candidate.experience_years_months,
        text=candidate.experience_text,
        positions=candidate.positions,
        today=reference,
    )

    notice_days = candidate.notice_period_days
    notice_text = _clean(candidate.notice_period_text)
    if notice_days is None and notice_text is not None:
        notice_days = parse_notice_period(notice_text)
    if notice_days is not None:
        notice_text = None

    full_name = _clean(candidate.full_name)
    assert full_name is not None  # the contract requires a non-blank name

    return candidate.model_copy(
        update={
            "full_name": full_name,
            "profile_url": _clean(candidate.profile_url),
            "emails": emails,
            "phones": phones,
            "current_location": _clean(candidate.current_location),
            "preferred_locations": _dedupe_casefold(candidate.preferred_locations),
            "total_experience_years": years,
            "experience_years_months": None
            if years is not None
            else candidate.experience_years_months,
            "experience_text": None if years is not None else _clean(candidate.experience_text),
            "current_title": _clean(candidate.current_title),
            "current_employer": _clean(candidate.current_employer),
            "skills": canonical_skills(candidate.skills),
            "notice_period_days": notice_days,
            "notice_period_text": notice_text,
            "provider_job_ref": _clean(candidate.provider_job_ref),
        }
    )
