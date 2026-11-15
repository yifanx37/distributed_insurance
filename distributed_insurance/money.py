"""Money helpers.

Solidity works in integers; floats would introduce rounding drift in the
settlement. Everything here is ``decimal.Decimal``, rounded to ``CENT``.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal
from typing import Union

Money = Union[int, float, str, Decimal]

CENT = Decimal("0.01")


def to_money(value: Money) -> Decimal:
    """Convert to Decimal. Floats go through ``str`` to avoid binary noise."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(value)


def round_down(value: Decimal) -> Decimal:
    """Round toward zero to the cent, so payouts never exceed what is held."""
    return value.quantize(CENT, rounding=ROUND_DOWN)


def to_rate(value: Money) -> Decimal:
    """Accept a rate as a fraction (0.08) or percentage string ("8%")."""
    if isinstance(value, str) and value.strip().endswith("%"):
        return Decimal(value.strip()[:-1]) / 100
    rate = to_money(value)
    if not (0 <= rate <= 1):
        raise ValueError(f"rate {value} must be between 0 and 1 (or a '%' string)")
    return rate
