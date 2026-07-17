"""Dynamic taker fee model (post-March-2026).

Per leg:  fee_usdc = shares * rate * p * (1 - p)
where p = average fill price and rate is the per-category peak rate.

The fee peaks at p=0.50 and goes to 0 at the extremes, so mid-priced legs are
the expensive ones. We always prefer the live per-market rate (from the CLOB /
Gamma market object's feeSchedule) over the static category table below.
"""
from __future__ import annotations

# Category peak rates from the prompt spec.
CATEGORY_RATES: dict[str, float] = {
    "crypto": 0.07,
    "weather": 0.05,
    "sports": 0.05,
    "economics": 0.06,
    "politics": 0.04,
    "finance": 0.04,
    "tech": 0.04,
    "culture": 0.05,
    "geopolitics": 0.00,
}

DEFAULT_RATE = 0.05

# Map Gamma tag labels (lowercased) onto our category buckets.
_TAG_TO_CATEGORY = {
    "crypto": "crypto",
    "bitcoin": "crypto",
    "ethereum": "crypto",
    "weather": "weather",
    "climate": "weather",
    "temperature": "weather",
    "sports": "sports",
    "nfl": "sports",
    "nba": "sports",
    "soccer": "sports",
    "economics": "economics",
    "economy": "economics",
    "inflation": "economics",
    "fed": "economics",
    "politics": "politics",
    "elections": "politics",
    "finance": "finance",
    "stocks": "finance",
    "tech": "tech",
    "ai": "tech",
    "culture": "culture",
    "movies": "culture",
    "awards": "culture",
    "geopolitics": "geopolitics",
    "war": "geopolitics",
}


def category_for_tags(tags: list[str]) -> str:
    """Best-effort category classification from a list of Gamma tag labels."""
    for t in tags:
        key = (t or "").strip().lower()
        if key in _TAG_TO_CATEGORY:
            return _TAG_TO_CATEGORY[key]
    return "culture"  # neutral default with a mid rate


def rate_for_category(category: str) -> float:
    return CATEGORY_RATES.get(category, DEFAULT_RATE)


def rate_from_fee_schedule(market: dict) -> float | None:
    """Extract the live taker rate from a Gamma/CLOB market object, if present.

    Returns None when fees are disabled or no usable rate is found, so callers
    can fall back to the category table.
    """
    if market.get("feesEnabled") is False:
        return 0.0
    fs = market.get("feeSchedule")
    if isinstance(fs, dict):
        rate = fs.get("rate")
        if isinstance(rate, (int, float)):
            return float(rate)
    return None


def leg_fee(shares: float, avg_price: float, rate: float) -> float:
    """Fee in USDC for a single leg."""
    p = max(0.0, min(1.0, avg_price))
    return shares * rate * p * (1.0 - p)


def effective_rate(market: dict, tags: list[str]) -> float:
    """Prefer the live per-market rate; fall back to the category table."""
    live = rate_from_fee_schedule(market)
    if live is not None:
        return live
    return rate_for_category(category_for_tags(tags))
