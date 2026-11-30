"""Property 2: experience parsing is bounded and order-independent (Requirement 5.3)."""

import random as random_module
from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from hiring_platform.ingestion.normalize import experience_from_positions, parse_experience_text
from hiring_platform.sourcing.contract import Position
from tests.properties.strategies import TODAY, positions


def bounded(value: Decimal | None) -> bool:
    return value is None or (Decimal(0) <= value <= Decimal(70) and value == round(value, 2))


@given(st.text(max_size=60))
def test_text_parsing_is_bounded(text: str) -> None:
    assert bounded(parse_experience_text(text))


@given(st.lists(positions, max_size=8), st.randoms())
def test_positions_are_bounded_and_order_independent(
    items: list[Position], random: random_module.Random
) -> None:
    result = experience_from_positions(items, TODAY)
    assert bounded(result)
    shuffled = list(items)
    random.shuffle(shuffled)
    assert experience_from_positions(shuffled, TODAY) == result


@given(st.lists(positions, min_size=1, max_size=6))
def test_duplicated_positions_count_once(items: list[Position]) -> None:
    assert experience_from_positions(items + items, TODAY) == experience_from_positions(
        items, TODAY
    )
