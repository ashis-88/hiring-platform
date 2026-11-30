"""Search filtering shared by both fake partners."""

from collections.abc import Iterable
from decimal import Decimal

from fake_sources.dataset import Listing


def _split(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip().casefold() for part in value.split(",") if part.strip()]


def matches(
    listing: Listing,
    *,
    keywords: str | None,
    locations: str | None,
    min_years: Decimal | None,
    max_years: Decimal | None,
) -> bool:
    person = listing.person
    words = _split(keywords)
    if words:
        haystack = " ".join((*person.skills, person.title)).casefold()
        if not any(word in haystack for word in words):
            return False
    places = _split(locations)
    if places and person.city.casefold() not in places:
        return False
    years = Decimal(person.experience_months) / 12
    if min_years is not None and years < min_years:
        return False
    return not (max_years is not None and years > max_years)


def filtered(
    listings: Iterable[Listing],
    *,
    keywords: str | None,
    locations: str | None,
    min_years: Decimal | None,
    max_years: Decimal | None,
) -> list[Listing]:
    return [
        item
        for item in listings
        if matches(
            item,
            keywords=keywords,
            locations=locations,
            min_years=min_years,
            max_years=max_years,
        )
    ]
