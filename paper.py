"""Paper logging: record every detected opportunity with a full book snapshot
and a 60-second follow-up recheck to measure decay speed.

This dataset is what tells us whether going LIVE is worth it.
"""
from __future__ import annotations

import threading
import time

from arb import evaluate_basket
from books import fetch_event_books
from common import RateLimitedSession, get_logger
from store import Store

_log = get_logger("paper")


class PaperLogger:
    def __init__(self, store: Store, session: RateLimitedSession, rate_fn,
                 executable_fn):
        self.store = store
        self.session = session
        self.rate_fn = rate_fn                # event -> float
        self.executable_fn = executable_fn    # BasketResult -> bool
        self._threads: list[threading.Thread] = []

    def log(self, event: dict, result, books: dict, source: str) -> int:
        executable = self.executable_fn(result)
        opp_id = self.store.record_opportunity(result, executable, books, source)
        self._schedule_recheck(event, result, opp_id)
        return opp_id

    def _schedule_recheck(self, event, result, opp_id):
        def _recheck():
            try:
                time.sleep(60)
                books = fetch_event_books(self.session, event, side=result.side)
                r2 = evaluate_basket(event, books, result.size,
                                     self.rate_fn(event), result.side)
                self.store.record_recheck(opp_id, 60.0, r2.net_edge,
                                          self.executable_fn(r2))
            except Exception as exc:
                _log.warning("recheck failed for opp %s: %s", opp_id, exc)
        t = threading.Thread(target=_recheck, daemon=True)
        t.start()
        self._threads.append(t)
