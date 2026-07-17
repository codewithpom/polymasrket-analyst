"""Watchlist tier: subscribe to the CLOB market WebSocket for the top events by
liquidity, keep their books in memory, and re-evaluate baskets on every change.

Target: <100 ms from a book update to a basket verdict. The WS `book` message
carries a full snapshot per asset; `price_change` messages carry deltas. We keep
it simple and robust by re-fetching a fresh full snapshot from the message
payload where available and falling back to the in-memory book otherwise.
"""
from __future__ import annotations

import json
import threading
import time

import websocket  # websocket-client

from common import CONFIG, get_logger

_log = get_logger("watchlist")


class Watchlist:
    def __init__(self, on_book_change):
        """on_book_change(token_id) -> called whenever a watched book changes."""
        self.on_book_change = on_book_change
        self._books: dict[str, dict] = {}          # token_id -> {'asks','bids'}
        self._token_to_event: dict[str, str] = {}  # token_id -> event_id
        self._events: dict[str, dict] = {}         # event_id -> event
        self._tokens: list[str] = []
        self._lock = threading.Lock()
        self._ws: websocket.WebSocketApp | None = None
        self._thread: threading.Thread | None = None
        # 0 until the first real WS message arrives: until then the sweep tier
        # treats the WS feed as stale and covers the watchlist via REST.
        self._last_msg_ts = 0.0
        self._stop = False

    # ---- public API ----
    def set_watch(self, events: list[dict]) -> None:
        """Replace the watched set with the given events (already parsed)."""
        with self._lock:
            self._events = {str(e["id"]): e for e in events}
            self._token_to_event = {}
            tokens = []
            for e in events:
                for m in e["_markets"]:
                    for tok in m["_tokens"]:
                        self._token_to_event[tok] = str(e["id"])
                        tokens.append(tok)
            self._tokens = tokens
        self._restart_ws()

    def get_books(self, event_id: str) -> dict[str, dict]:
        with self._lock:
            return dict(self._books)

    def event_for_token(self, token_id: str):
        with self._lock:
            eid = self._token_to_event.get(token_id)
            return self._events.get(eid) if eid else None

    def snapshot_for_event(self, event: dict) -> dict[str, dict]:
        with self._lock:
            out = {}
            for m in event["_markets"]:
                for tok in m["_tokens"]:
                    if tok in self._books:
                        out[tok] = self._books[tok]
            return out

    def last_msg_age(self) -> float:
        return time.time() - self._last_msg_ts

    def stop(self) -> None:
        self._stop = True
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass

    # ---- WS internals ----
    def _restart_ws(self) -> None:
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass
        if not self._tokens:
            return
        self._thread = threading.Thread(target=self._run_ws, daemon=True)
        self._thread.start()

    def _run_ws(self) -> None:
        with self._lock:
            tokens = list(self._tokens)
        url = CONFIG["clob_ws"]

        def on_open(ws):
            ws.send(json.dumps({"assets_ids": tokens, "type": "market"}))
            _log.info("WS subscribed to %d tokens", len(tokens))

        def on_message(ws, message):
            self._last_msg_ts = time.time()
            try:
                data = json.loads(message)
            except ValueError:
                return
            msgs = data if isinstance(data, list) else [data]
            for msg in msgs:
                self._handle_msg(msg)

        def on_error(ws, error):
            _log.warning("WS error: %s", error)

        def on_close(ws, code, reason):
            _log.info("WS closed (%s %s)", code, reason)

        backoff = 3.0
        fail_streak = 0
        while not self._stop:
            connected_at = time.time()
            try:
                self._ws = websocket.WebSocketApp(
                    url, on_open=on_open, on_message=on_message,
                    on_error=on_error, on_close=on_close)
                self._ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:
                _log.warning("WS run_forever crashed: %s", exc)
            if self._stop:
                break
            # A connection that survived a while resets backoff; rapid failures
            # (e.g. proxy/policy denial of the WS host) back off up to 5 min so
            # we don't spam. The REST sweep tier covers events either way.
            if time.time() - connected_at > 30:
                backoff, fail_streak = 3.0, 0
            else:
                fail_streak += 1
                backoff = min(backoff * 2, 300)
                if fail_streak == 3:
                    _log.warning("WS unreachable after %d attempts; backing off "
                                 "to %.0fs (REST sweep tier remains active)",
                                 fail_streak, backoff)
            self._sleep_backoff(backoff)

    def _sleep_backoff(self, seconds: float) -> None:
        end = time.time() + seconds
        while not self._stop and time.time() < end:
            time.sleep(min(2, end - time.time()))

    def _handle_msg(self, msg: dict) -> None:
        etype = msg.get("event_type")
        token = msg.get("asset_id") or msg.get("market")
        if etype == "book":
            book = {"asks": msg.get("asks") or msg.get("sells") or [],
                    "bids": msg.get("bids") or msg.get("buys") or []}
            with self._lock:
                self._books[token] = book
            if token:
                self._fire(token)
        elif etype == "price_change":
            # Apply level deltas to the in-memory book.
            changes = msg.get("changes") or msg.get("price_changes") or []
            with self._lock:
                book = self._books.setdefault(token, {"asks": [], "bids": []})
                self._apply_changes(book, changes)
            if token:
                self._fire(token)

    @staticmethod
    def _apply_changes(book: dict, changes: list) -> None:
        for ch in changes:
            side = ch.get("side")
            price = ch.get("price")
            size = ch.get("size")
            if price is None:
                continue
            key = "asks" if str(side).upper() in ("SELL", "ASK", "ASKS") else "bids"
            levels = [l for l in book.get(key, []) if l.get("price") != price]
            if size is not None and float(size) > 0:
                levels.append({"price": price, "size": size})
            book[key] = levels

    def _fire(self, token: str) -> None:
        try:
            self.on_book_change(token)
        except Exception as exc:
            _log.exception("on_book_change error: %s", exc)
