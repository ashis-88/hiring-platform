"""Merge lineage: every candidate connected to a set of candidates through ``merged_into``.

A merge moves contacts, profiles, CVs and applications to the survivor but keeps the absorbed row
with a pointer. A hold or a data subject names one candidate id, which may be either side of a
merge made before or after; both sides are the same person, so holds and privacy requests apply to
the whole connected set.
"""

from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_LINEAGE = text(
    """
    WITH RECURSIVE edges(a, b) AS (
        SELECT id, merged_into FROM candidates WHERE merged_into IS NOT NULL
        UNION ALL
        SELECT merged_into, id FROM candidates WHERE merged_into IS NOT NULL
    ), connected(id) AS (
        SELECT unnest(CAST(:seeds AS uuid[]))
        UNION
        SELECT e.b FROM edges e JOIN connected c ON e.a = c.id
    )
    SELECT c.id FROM connected c JOIN candidates k ON k.id = c.id
    """
)


async def merge_lineage(session: AsyncSession, seeds: Iterable[UUID]) -> frozenset[UUID]:
    """The seeds that exist in this tenant, and every candidate merged with them."""

    seed_list = sorted(set(seeds))
    if not seed_list:
        return frozenset()
    rows = await session.scalars(_LINEAGE, {"seeds": seed_list})
    return frozenset(rows.all())
