"""Order-book normalization and marginal book-walking.

Polymarket CLOB returns `asks` in DESCENDING price order and `bids` in
ASCENDING price order. We always re-sort so book-walking consumes the true
cheapest liquidity first.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class WalkResult:
    filled: float          # shares actually filled (== requested when fillable)
    cost: float            # total USDC cost for the filled shares
    avg_price: float       # cost / filled (0 if nothing filled)
    fillable: bool         # True iff the book could fill the full request


def normalize_levels(raw: list, ascending: bool) -> list[tuple[float, float]]:
    """Convert raw [{'price','size'}, ...] into sorted (price, size) tuples."""
    levels: list[tuple[float, float]] = []
    for lvl in raw or []:
        try:
            price = float(lvl["price"])
            size = float(lvl["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if size <= 0:
            continue
        levels.append((price, size))
    levels.sort(key=lambda x: x[0], reverse=not ascending)
    return levels


def walk_asks(asks: list, shares: float) -> WalkResult:
    """Cost to BUY `shares` by consuming asks from cheapest upward."""
    levels = normalize_levels(asks, ascending=True)
    remaining = shares
    cost = 0.0
    for price, size in levels:
        if remaining <= 0:
            break
        take = min(remaining, size)
        cost += take * price
        remaining -= take
    filled = shares - remaining
    fillable = remaining <= 1e-9
    avg = (cost / filled) if filled > 1e-12 else 0.0
    return WalkResult(filled=filled, cost=cost, avg_price=avg, fillable=fillable)


def best_ask(asks: list) -> float | None:
    levels = normalize_levels(asks, ascending=True)
    return levels[0][0] if levels else None
