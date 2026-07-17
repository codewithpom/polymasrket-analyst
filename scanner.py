"""Scanner: sweep tier (REST) + evaluation pipeline. Watchlist WS tier is in
watchlist.py and driven from here.

Every detected opportunity (fillable basket, whether or not it clears the
profit threshold) is logged to the paper store with a 60-second follow-up
recheck. Baskets that clear fees + the min-profit threshold are alerted and
handed to the executor callback (if provided).
"""
from __future__ import annotations

import argparse
import threading
import time

import alerts
import fees as fee_model
from arb import BasketResult, best_basket, evaluate_basket
from books import fetch_event_books
from common import CONFIG, RateLimitedSession, get_logger
from discovery import Discovery
from paper import PaperLogger
from store import get_store

_log = get_logger("scanner")


def is_executable(result: BasketResult) -> bool:
    """Clears fees plus the configured minimum profit threshold."""
    if result is None or not result.fillable:
        return False
    if result.net_edge < CONFIG["min_profit_usd"]:
        return False
    if result.net_edge_frac < CONFIG["min_profit_frac"]:
        return False
    return True


class Scanner:
    def __init__(self, session: RateLimitedSession | None = None,
                 exec_callback=None):
        self.session = session or RateLimitedSession()
        self.store = get_store()
        self.exec_callback = exec_callback
        self.last_scan_ts = time.time()
        self.paper = PaperLogger(self.store, self.session,
                                 self._event_rate, is_executable)

    # ---- evaluation of a single event given already-fetched books ----
    def evaluate_event(self, event: dict, books: dict, source: str,
                       new_outcome: bool = False) -> BasketResult | None:
        rate = self._event_rate(event)
        result = best_basket(event, books,
                             [float(s) for s in CONFIG["test_sizes"]], rate)
        if result is None:
            return None
        executable = is_executable(result)
        self.paper.log(event, result, books, source)
        if executable:
            _log.info("EXECUTABLE %s %s net=$%.2f", result.side,
                      result.event_title[:40], result.net_edge)
            alerts.alert_opportunity(result, True, source +
                                     (":NEW_OUTCOME" if new_outcome else ""))
            if self.exec_callback is not None:
                try:
                    self.exec_callback(event, result, books)
                except Exception as exc:  # never let exec crash the scanner
                    _log.exception("exec_callback error: %s", exc)
        elif new_outcome and result.fillable:
            # New outcomes are noteworthy even when not yet arb.
            alerts.alert_opportunity(result, False, source + ":NEW_OUTCOME")
        return result

    def _event_rate(self, event: dict) -> float:
        markets = event.get("_markets") or event.get("markets") or []
        tags = event.get("_tags") or []
        # Use the max live/category rate across legs (conservative on fees).
        rates = [fee_model.effective_rate(m, tags) for m in markets]
        return max(rates) if rates else fee_model.DEFAULT_RATE

    # ---- sweep tier ----
    def sweep_once(self, events: list[dict], new_flags: list[dict] | None = None):
        new_ids = {str(f["event"].get("id")) for f in (new_flags or [])}
        best_seen: BasketResult | None = None
        for ev in events:
            books = fetch_event_books(self.session, ev, side="BOTH")
            if len(books) < len(ev["_markets"]):
                continue  # incomplete book set this round
            r = self.evaluate_event(ev, books, "sweep",
                                    new_outcome=str(ev.get("id")) in new_ids)
            if r and r.fillable and (best_seen is None or
                                     r.net_edge > best_seen.net_edge):
                best_seen = r
            self.last_scan_ts = time.time()
        return best_seen


def _run_once(limit: int = 5):
    """Smoke test: walk real books and print basket sums for N events."""
    sess = RateLimitedSession()
    disc = Discovery(sess)
    events, new_flags = disc.sweep()
    scanner = Scanner(sess)
    print(f"\n=== negRisk sweep smoke test: {len(events)} eligible events ===\n")
    shown = 0
    best = None
    for ev in events:
        if shown >= limit:
            break
        books = fetch_event_books(sess, ev, side="BOTH")
        if len(books) < len(ev["_markets"]):
            continue
        rate = scanner._event_rate(ev)
        print(f"[{ev['title'][:55]}]  N={len(ev['_markets'])}  "
              f"liq=${ev['_liquidity']:.0f}  rate={rate}")
        for side in ("LONG", "SHORT"):
            r = evaluate_basket(ev, books, 20.0, rate, side)
            top_sum = sum(l.avg_price for l in r.legs if l.filled)
            status = "fillable" if r.fillable else "NOT fillable @20"
            print(f"   {side:5s}: sum(avg fill px @20)={top_sum:.4f}  "
                  f"cost=${r.gross_cost:.2f} fee=${r.total_fee:.2f} "
                  f"payout=${r.payout:.2f} net=${r.net_edge:+.3f} [{status}]")
        r = scanner.evaluate_event(ev, books, "smoke")
        if r and r.fillable and (best is None or r.net_edge > best.net_edge):
            best = r
        shown += 1
        print()
    if best:
        print(f"Closest-to-arb basket: {best.side} '{best.event_title[:40]}' "
              f"size={best.size:g} net=${best.net_edge:+.3f} "
              f"({best.net_edge_frac*100:+.2f}%)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true",
                    help="walk real books and print basket sums for 5 events")
    ap.add_argument("--limit", type=int, default=5)
    args = ap.parse_args()
    if args.once:
        _run_once(args.limit)
    else:
        print("use --once for a one-shot smoke test, or run main.py for the service")
