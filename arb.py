"""Basket arbitrage evaluation for negRisk events.

LONG basket:  buy S YES on every outcome -> guaranteed S * $1.
    arb iff cost_to_buy_all_YES(S) + fees < S * 1.00
SHORT basket: buy S NO on every outcome  -> guaranteed S * $(N-1).
    arb iff cost_to_buy_all_NO(S)  + fees < S * (N-1)

Costs come exclusively from marginal book-walking (orderbook.walk_asks),
never top-of-book sums.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import fees as fee_model
from orderbook import walk_asks


@dataclass
class LegQuote:
    outcome: str
    token_id: str
    filled: float
    cost: float
    avg_price: float
    fee: float
    fillable: bool


@dataclass
class BasketResult:
    event_id: str
    event_title: str
    side: str                 # "LONG" or "SHORT"
    n: int
    size: float
    fillable: bool
    gross_cost: float = 0.0
    total_fee: float = 0.0
    payout: float = 0.0
    legs: list[LegQuote] = field(default_factory=list)

    @property
    def net_edge(self) -> float:
        """Guaranteed payout minus (cost + fees). Positive => arbitrage."""
        return self.payout - (self.gross_cost + self.total_fee)

    @property
    def net_edge_frac(self) -> float:
        denom = self.gross_cost + self.total_fee
        return (self.net_edge / denom) if denom > 1e-9 else 0.0


def _eval_side(event_id, title, side, legs_input, size, rate) -> BasketResult:
    """legs_input: list of (outcome, token_id, asks). Uses index 0=YES,1=NO
    handled by caller — here every entry is the *book we must buy from*."""
    n = len(legs_input)
    res = BasketResult(event_id=event_id, event_title=title, side=side,
                       n=n, size=size, fillable=True)
    payout = size * (1.0 if side == "LONG" else (n - 1))
    res.payout = payout
    for outcome, token_id, asks in legs_input:
        w = walk_asks(asks, size)
        f = fee_model.leg_fee(w.filled, w.avg_price, rate) if w.filled else 0.0
        res.legs.append(LegQuote(
            outcome=outcome, token_id=token_id, filled=w.filled,
            cost=w.cost, avg_price=w.avg_price, fee=f, fillable=w.fillable,
        ))
        res.gross_cost += w.cost
        res.total_fee += f
        if not w.fillable:
            res.fillable = False
    return res


def evaluate_basket(event: dict, books: dict[str, dict], size: float,
                    rate: float, side: str) -> BasketResult:
    """Evaluate one basket side at one size.

    event: dict with 'id','title','markets'. Each market has clobTokenIds
           [yesToken, noToken] (already parsed to a list) and 'groupItemTitle'.
    books: {token_id: {'asks':[...], 'bids':[...]}}
    """
    legs_input = []
    markets = event.get("_markets") or event["markets"]
    for m in markets:
        tokens = m["_tokens"]  # parsed [yes, no]
        outcome = m.get("groupItemTitle") or m.get("question") or "?"
        if side == "LONG":
            tok = tokens[0]
        else:
            tok = tokens[1]
        book = books.get(tok) or {}
        legs_input.append((outcome, tok, book.get("asks")))
    return _eval_side(event["id"], event.get("title", ""), side,
                      legs_input, size, rate)


def best_basket(event: dict, books: dict[str, dict], sizes: list[float],
                rate: float) -> BasketResult | None:
    """Return the best (highest net_edge) fillable basket across both sides
    and all candidate sizes, or None if nothing is fillable."""
    best: BasketResult | None = None
    for side in ("LONG", "SHORT"):
        for size in sizes:
            r = evaluate_basket(event, books, size, rate, side)
            if not r.fillable:
                continue
            if best is None or r.net_edge > best.net_edge:
                best = r
    return best
