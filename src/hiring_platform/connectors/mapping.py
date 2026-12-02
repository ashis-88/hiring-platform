"""Contract-driven mapping from a partner profile to ``sourced-candidate-v1``.

The field paths come from the contract's ``profile.fields``. Partner JSON is untrusted: each reader
checks the type and raises :class:`MappingError` naming the contract field (never the value), so
a quarantine reason says what broke without copying personal data.
"""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from hiring_platform.connectors.contract import (
    EducationMap,
    PositionsMap,
    ProfileFieldMap,
    TimeFormat,
)
from hiring_platform.connectors.paths import get_path, is_wrong_type
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.sourcing import mapping as m
from hiring_platform.sourcing.contract import (
    Compensation,
    Education,
    Position,
    ResumeRef,
    SourcedCandidateV1,
    YearMonth,
    YearsMonths,
)
from hiring_platform.sourcing.errors import MappingError


def _value(raw: Any, path: str | None, name: str) -> Any:
    if path is None:
        return None
    value = get_path(raw, path)
    if is_wrong_type(value):
        raise MappingError(f"invalid_type:{name}")
    return value


def text(raw: Any, path: str | None, name: str, *, required: bool = False) -> str | None:
    value = _value(raw, path, name)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise MappingError(f"missing_field:{name}")
        return None
    if isinstance(value, int | float) and not isinstance(value, bool) and name.endswith("_id"):
        return str(value)  # numeric identifiers are common; keep them as text
    if not isinstance(value, str):
        raise MappingError(f"invalid_type:{name}")
    return value


def integer(raw: Any, path: str | None, name: str) -> int | None:
    value = _value(raw, path, name)
    if value is None:
        return None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int):
        raise MappingError(f"invalid_type:{name}")
    result: int = value
    return result


def decimal(raw: Any, path: str | None, name: str) -> Decimal | None:
    value = _value(raw, path, name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise MappingError(f"invalid_type:{name}")
    try:
        return Decimal(str(value).strip())
    except InvalidOperation:
        raise MappingError(f"invalid_value:{name}") from None


def strings(raw: Any, path: str | None, name: str, *, separator: str | None = None) -> list[str]:
    value = _value(raw, path, name)
    if value is None:
        return []
    if isinstance(value, str):
        parts = value.split(separator) if separator else [value]
        return [part.strip() for part in parts if part.strip()]
    if not isinstance(value, list):
        raise MappingError(f"invalid_type:{name}")
    out: list[str] = []
    for item in value:
        if item is None:
            continue
        if not isinstance(item, str):
            raise MappingError(f"invalid_type:{name}")
        if item.strip():
            out.append(item.strip())
    return out


def timestamp(value: Any, fmt: TimeFormat, name: str) -> datetime | None:
    if value is None:
        return None
    if fmt == "iso8601":
        if not isinstance(value, str):
            raise MappingError(f"invalid_type:{name}")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise MappingError(f"invalid_value:{name}") from None
        if parsed.tzinfo is None:
            raise MappingError(f"invalid_value:{name}")
        return parsed
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise MappingError(f"invalid_type:{name}")
    seconds = value / 1000 if fmt == "epoch_millis" else value
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError):
        raise MappingError(f"invalid_value:{name}") from None


def format_timestamp(moment: datetime, fmt: TimeFormat) -> str:
    if fmt == "iso8601":
        return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")
    seconds = moment.timestamp()
    return str(int(seconds * 1000)) if fmt == "epoch_millis" else str(int(seconds))


def _objects(raw: Any, path: str, name: str) -> list[dict[str, Any]]:
    value = _value(raw, path, name)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise MappingError(f"invalid_type:{name}")
    return value


def _position(entry: dict[str, Any], spec: PositionsMap) -> Position | None:
    start_year = integer(entry, spec.start_year, "positions.start_year")
    if start_year is None:
        return None
    start_month = integer(entry, spec.start_month, "positions.start_month") or 1
    end_year = integer(entry, spec.end_year, "positions.end_year")
    end_month = integer(entry, spec.end_month, "positions.end_month") or 12
    title = text(entry, spec.title, "positions.title")
    employer = text(entry, spec.employer, "positions.employer")
    start = _year_month(start_year, start_month)
    end = _year_month(end_year, end_month) if end_year is not None else None
    return m.build(lambda: Position(title=title, employer=employer, start=start, end=end))


def _year_month(year: int, month: int) -> YearMonth:
    return m.build(lambda: YearMonth(year=year, month=month))


def _positions(raw: Any, spec: PositionsMap) -> tuple[Position, ...]:
    found = (_position(entry, spec) for entry in _objects(raw, spec.path, "positions"))
    return tuple(position for position in found if position is not None)


def _education_entry(entry: dict[str, Any], spec: EducationMap) -> Education:
    degree = text(entry, spec.degree, "education.degree")
    institute = text(entry, spec.institute, "education.institute")
    year = integer(entry, spec.year, "education.year")
    return m.build(lambda: Education(degree=degree, institute=institute, year=year))


def _education(raw: Any, spec: EducationMap) -> tuple[Education, ...]:
    return tuple(_education_entry(entry, spec) for entry in _objects(raw, spec.path, "education"))


def _compensation(amount: Decimal, currency: str) -> Compensation:
    return m.build(lambda: Compensation(amount=amount, currency=currency))


def _resume(resume_id: str, filename: str | None, media_type: str | None) -> ResumeRef:
    return m.build(
        lambda: ResumeRef(
            provider_resume_id=resume_id, filename=filename, declared_media_type=media_type
        )
    )


def _years_months(total_months: int) -> YearsMonths:
    return m.build(lambda: YearsMonths(years=total_months // 12, months=total_months % 12))


def to_sourced_candidate(
    provider: SourceProvider, fields: ProfileFieldMap, raw: dict[str, Any]
) -> SourcedCandidateV1:
    profile_id = text(raw, fields.source_profile_id, "source_profile_id", required=True)
    if fields.full_name is not None:
        full_name = text(raw, fields.full_name, "full_name", required=True) or ""
    else:
        first = text(raw, fields.first_name, "first_name") or ""
        last = text(raw, fields.last_name, "last_name") or ""
        full_name = f"{first} {last}".strip()
        if not full_name:
            raise MappingError("missing_field:first_name")

    years_months = None
    if fields.experience_years is not None or fields.experience_months is not None:
        years = integer(raw, fields.experience_years, "experience_years")
        months = integer(raw, fields.experience_months, "experience_months")
        if years is not None or months is not None:
            total_months = (years or 0) * 12 + (months or 0)
            years_months = _years_months(total_months)

    compensation = None
    amount = decimal(raw, fields.compensation_amount, "compensation_amount")
    if amount is not None:
        currency = (
            text(raw, fields.compensation_currency, "compensation_currency")
            or fields.compensation_default_currency
        )
        if currency is None:
            raise MappingError("missing_field:compensation_currency")
        compensation = _compensation(amount, currency)

    resume = None
    resume_id = text(raw, fields.resume_id, "resume_id")
    if resume_id is not None:
        resume = _resume(
            resume_id,
            text(raw, fields.resume_filename, "resume_filename"),
            text(raw, fields.resume_media_type, "resume_media_type"),
        )

    positions = _positions(raw, fields.positions) if fields.positions else ()
    current = next((p for p in positions if p.end is None), positions[0] if positions else None)
    last_modified = timestamp(
        _value(raw, fields.last_modified, "last_modified"),
        fields.last_modified_format,
        "last_modified",
    )
    total_years = decimal(raw, fields.total_experience_years, "total_experience_years")
    notice_days = integer(raw, fields.notice_period_days, "notice_period_days")

    return m.build(
        lambda: SourcedCandidateV1(
            provider=provider,
            source_profile_id=profile_id or "",
            full_name=full_name,
            profile_url=text(raw, fields.profile_url, "profile_url"),
            emails=tuple(strings(raw, fields.emails, "emails")),
            phones=tuple(strings(raw, fields.phones, "phones")),
            current_location=text(raw, fields.current_location, "current_location"),
            preferred_locations=tuple(
                strings(raw, fields.preferred_locations, "preferred_locations")
            ),
            total_experience_years=total_years,
            experience_years_months=years_months,
            experience_text=text(raw, fields.experience_text, "experience_text"),
            positions=positions,
            current_title=text(raw, fields.current_title, "current_title")
            or (current.title if current else None),
            current_employer=text(raw, fields.current_employer, "current_employer")
            or (current.employer if current else None),
            skills=tuple(
                strings(raw, fields.skills, "skills", separator=fields.skills_separator)
            ),
            education=_education(raw, fields.education) if fields.education else (),
            notice_period_days=notice_days,
            notice_period_text=text(raw, fields.notice_period_text, "notice_period_text"),
            expected_compensation=compensation,
            resume=resume,
            provider_job_ref=text(raw, fields.provider_job_ref, "provider_job_ref"),
            last_modified=last_modified,
        )
    )
