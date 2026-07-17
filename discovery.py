"""Gamma event discovery: refresh the eligible negRisk universe and flag
newly-added outcomes (classic mispricing moments)."""
from __future__ import annotations

import json

from common import CONFIG, RateLimitedSession, get_logger

_log = get_logger("discovery")


def parse_tokens(market: dict) -> list[str] | None:
    """Parse clobTokenIds (a JSON string array [yesToken, noToken])."""
    raw = market.get("clobTokenIds")
    if not raw:
        return None
    try:
        toks = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return None
    if not isinstance(toks, list) or len(toks) < 2:
        return None
    return [str(toks[0]), str(toks[1])]


def event_tags(event: dict) -> list[str]:
    return [t.get("label", "") for t in (event.get("tags") or [])]


def _is_placeholder_outcome(market: dict) -> bool:
    """Detect unnamed/placeholder 'other' outcomes."""
    if market.get("negRiskOther") is True:
        return True
    title = (market.get("groupItemTitle") or "").strip().lower()
    return title in ("", "other", "another", "n/a", "tbd")


def eligible_markets(event: dict) -> list[dict] | None:
    """Return the list of open markets with parsed `_tokens`, or None if the
    event should be skipped entirely."""
    markets = []
    for m in event.get("markets") or []:
        if m.get("closed"):
            continue
        if m.get("enableOrderBook") is False:
            continue
        if _is_placeholder_outcome(m):
            # Unnamed 'other' bucket -> incomplete universe, skip whole event.
            return None
        toks = parse_tokens(m)
        if not toks:
            return None
        m = dict(m)
        m["_tokens"] = toks
        markets.append(m)
    return markets or None


def is_eligible(event: dict) -> bool:
    if not event.get("negRisk"):
        return False
    if event.get("negRiskAugmented") is True:
        return False
    if event.get("closed"):
        return False
    liq = event.get("liquidity") or event.get("liquidityClob") or 0
    try:
        liq = float(liq)
    except (TypeError, ValueError):
        liq = 0.0
    if liq < CONFIG["min_liquidity"]:
        return False
    return True


class Discovery:
    def __init__(self, session: RateLimitedSession | None = None):
        self.session = session or RateLimitedSession()
        # event_id -> set of outcome token ids seen (to detect new outcomes)
        self._seen_outcomes: dict[str, set[str]] = {}

    def _fetch_page(self, offset: int) -> list[dict]:
        url = f"{CONFIG['gamma_base']}/events"
        params = {"closed": "false", "limit": 100, "offset": offset}
        data = self.session.get_json(url, params=params)
        return data if isinstance(data, list) else []

    def sweep(self, max_pages: int = 60) -> tuple[list[dict], list[dict]]:
        """Full sweep. Returns (eligible_events, new_outcome_flags).

        Each eligible event dict is augmented with `_markets` (parsed markets),
        `_tags`, and `_liquidity`. new_outcome_flags is a list of
        {event, new_outcomes} for events that gained outcomes since last sweep.
        """
        eligible: list[dict] = []
        new_flags: list[dict] = []
        offset = 0
        pages = 0
        while pages < max_pages:
            try:
                page = self._fetch_page(offset)
            except Exception as exc:  # 422 == offset past end of results
                _log.info("pagination stopped at offset %d (%s)", offset,
                          type(exc).__name__)
                break
            if not page:
                break
            for ev in page:
                if not is_eligible(ev):
                    continue
                markets = eligible_markets(ev)
                if not markets:
                    continue
                n = len(markets)
                if not (CONFIG["min_outcomes"] <= n <= CONFIG["max_outcomes"]):
                    continue
                ev_out = dict(ev)
                ev_out["_markets"] = markets
                ev_out["_tags"] = event_tags(ev)
                try:
                    ev_out["_liquidity"] = float(
                        ev.get("liquidity") or ev.get("liquidityClob") or 0
                    )
                except (TypeError, ValueError):
                    ev_out["_liquidity"] = 0.0
                eligible.append(ev_out)

                # new-outcome detection
                eid = str(ev.get("id"))
                cur = {m["_tokens"][0] for m in markets}
                prev = self._seen_outcomes.get(eid)
                if prev is not None:
                    added = cur - prev
                    if added:
                        new_flags.append({"event": ev_out, "new_count": len(added)})
                self._seen_outcomes[eid] = cur
            offset += 100
            pages += 1
        eligible.sort(key=lambda e: e["_liquidity"], reverse=True)
        _log.info("sweep: %d eligible negRisk events (%d pages), %d with new outcomes",
                   len(eligible), pages, len(new_flags))
        return eligible, new_flags


if __name__ == "__main__":
    d = Discovery()
    ev, nf = d.sweep()
    for e in ev[:10]:
        print(f"{e['_liquidity']:>12.0f}  N={len(e['_markets']):>2}  {e['title'][:60]}")
    print(f"total eligible: {len(ev)}")
