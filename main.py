"""Supervisor: orchestrates discovery + sweep scanner + WS watchlist + executor.

- Heartbeat file every loop.
- HALT file: if present, cancel open orders (best effort) and stop executing.
- Auto-restart of crashed worker threads.
- Daily summary at 00:30 UTC; staleness alert if no scan in staleness_alert_sec.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

import alerts
from common import CONFIG, ROOT, RateLimitedSession, env_flag, get_logger
from discovery import Discovery
from executor import Executor, HALT_FILE
from scanner import Scanner
from store import get_store
from watchlist import Watchlist

_log = get_logger("main")
HEARTBEAT = ROOT / "data" / "heartbeat"


class Supervisor:
    def __init__(self):
        self.session = RateLimitedSession()
        self.store = get_store()
        self.executor = Executor()
        self.scanner = Scanner(self.session, exec_callback=self._on_executable)
        self.discovery = Discovery(self.session)
        self.watchlist = Watchlist(self._on_ws_change)
        self._events: list[dict] = []
        self._events_lock = threading.Lock()
        self._stop = False
        self._last_summary_day = None
        self._last_stale_alert = 0.0

    # ---- executor gate ----
    def _on_executable(self, event, result, books):
        if HALT_FILE.exists():
            _log.info("HALT present; not executing")
            return
        self.executor.maybe_execute(event, result, books)

    # ---- WS callback (watchlist tier) ----
    def _on_ws_change(self, token_id):
        event = self.watchlist.event_for_token(token_id)
        if not event:
            return
        books = self.watchlist.snapshot_for_event(event)
        if len(books) < 2 * len(event["_markets"]):
            return  # wait for a complete snapshot
        self.scanner.evaluate_event(event, books, "ws")

    # ---- worker loops ----
    def _discovery_loop(self):
        while not self._stop:
            try:
                events, new_flags = self.discovery.sweep()
                with self._events_lock:
                    self._events = events
                # top-N by liquidity form the WS watchlist
                watch = events[: CONFIG["watchlist_size"]]
                self.watchlist.set_watch(watch)
                for f in new_flags:
                    alerts.send(f"🆕 New outcome(s) added: "
                                f"{f['event']['title'][:50]} (+{f['new_count']})")
                _log.info("discovery refreshed: %d events, watchlist=%d",
                          len(events), len(watch))
            except Exception as exc:
                _log.exception("discovery loop error: %s", exc)
            self._sleep(CONFIG["discovery_interval_sec"])

    def _sweep_loop(self):
        # Wait for first discovery to populate events.
        while not self._stop and not self._events:
            time.sleep(2)
        while not self._stop:
            try:
                with self._events_lock:
                    events = list(self._events)
                # Normally the WS watchlist tier covers the top-N in real time and
                # the sweep only walks the tail. If the WS feed is stale/down
                # (e.g. blocked by network policy), fall back to sweeping ALL
                # eligible events via REST so nothing goes unscanned.
                ws_stale = self.watchlist.last_msg_age() > CONFIG["staleness_alert_sec"]
                if ws_stale:
                    to_sweep = events
                    _log.info("WS stale (%.0fs); sweeping all %d events via REST",
                              self.watchlist.last_msg_age(), len(events))
                else:
                    to_sweep = events[CONFIG["watchlist_size"]:]
                self.scanner.sweep_once(to_sweep)
                _log.info("sweep tier done: %d events", len(to_sweep))
            except Exception as exc:
                _log.exception("sweep loop error: %s", exc)
            self._sleep(CONFIG["sweep_interval_sec"])

    def _housekeeping_loop(self):
        while not self._stop:
            try:
                HEARTBEAT.write_text(str(time.time()))
                self._check_staleness()
                self._maybe_daily_summary()
                self._check_halt()
            except Exception as exc:
                _log.exception("housekeeping error: %s", exc)
            self._sleep(30)

    def _check_staleness(self):
        age = time.time() - self.scanner.last_scan_ts
        if age > CONFIG["staleness_alert_sec"] and \
                time.time() - self._last_stale_alert > CONFIG["staleness_alert_sec"]:
            alerts.alert_staleness("scanner", age)
            self._last_stale_alert = time.time()

    def _maybe_daily_summary(self):
        now = datetime.now(timezone.utc)
        if now.hour == 0 and now.minute >= 30 and \
                self._last_summary_day != now.date():
            summary = self.store.summary_since(time.time() - 86400)
            alerts.alert_daily_summary(summary)
            self._last_summary_day = now.date()

    def _check_halt(self):
        if HALT_FILE.exists() and self.executor.live and self.executor.client:
            try:
                self.executor.client.cancel_all()
                _log.info("HALT: cancelled all open orders")
            except Exception as exc:
                _log.warning("HALT cancel_all failed: %s", exc)

    def _sleep(self, seconds):
        end = time.time() + seconds
        while not self._stop and time.time() < end:
            time.sleep(min(2, end - time.time()))

    def _supervise(self, name, target):
        while not self._stop:
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            t.join()
            if self._stop:
                break
            _log.warning("worker %s exited; restarting in 5s", name)
            time.sleep(5)

    def run(self):
        alerts.send(f"🚀 negRisk arb service starting (LIVE={env_flag('LIVE')})")
        workers = [
            ("discovery", self._discovery_loop),
            ("sweep", self._sweep_loop),
            ("housekeeping", self._housekeeping_loop),
        ]
        threads = []
        for name, target in workers:
            t = threading.Thread(target=self._supervise, args=(name, target),
                                 name=f"sup-{name}", daemon=True)
            t.start()
            threads.append(t)
        _log.info("supervisor started with %d workers", len(workers))
        try:
            while not self._stop:
                time.sleep(1)
        except KeyboardInterrupt:
            self.stop()

    def stop(self):
        self._stop = True
        self.watchlist.stop()
        _log.info("supervisor stopping")


if __name__ == "__main__":
    Supervisor().run()
