"""Order-book fetching via CLOB REST (sweep tier)."""
from __future__ import annotations

from common import CONFIG, RateLimitedSession, get_logger

_log = get_logger("books")


def fetch_book(session: RateLimitedSession, token_id: str) -> dict | None:
    url = f"{CONFIG['clob_base']}/book"
    try:
        data = session.get_json(url, params={"token_id": token_id})
    except Exception as exc:
        _log.warning("book fetch failed for %s: %s", token_id[:12], exc)
        return None
    if not isinstance(data, dict):
        return None
    return {"asks": data.get("asks") or [], "bids": data.get("bids") or []}


def fetch_event_books(session: RateLimitedSession, event: dict,
                      side: str = "BOTH") -> dict[str, dict]:
    """Fetch books for all tokens of an event's markets.

    side: "LONG" fetches YES tokens only, "SHORT" NO tokens only, "BOTH" all.
    """
    books: dict[str, dict] = {}
    for m in event["_markets"]:
        yes_t, no_t = m["_tokens"][0], m["_tokens"][1]
        wanted = []
        if side in ("LONG", "BOTH"):
            wanted.append(yes_t)
        if side in ("SHORT", "BOTH"):
            wanted.append(no_t)
        for tok in wanted:
            b = fetch_book(session, tok)
            if b is not None:
                books[tok] = b
    return books
