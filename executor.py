"""Execution engine — gated by LIVE=1.

Discipline:
  1. Enforce risk caps BEFORE sizing (notional, per-hour, per-day, daily loss).
  2. Re-verify books immediately before firing (scan prices are stale).
  3. FOK every leg. On ANY leg failure, immediately market-out all filled legs.
  4. Never hold a partial basket longer than partial_max_hold_sec.
  5. Log fills to the local SQLite ledger — never trust platform balance/position
     endpoints in the hot path (known intermittent backend errors).

When LIVE!=1 this module runs in PAPER mode: it performs the full re-verify and
cap checks and logs a simulated execution, but places no orders.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import alerts
from arb import evaluate_basket
from books import fetch_event_books
from common import CONFIG, ROOT, RateLimitedSession, env_flag, get_logger
from scanner import is_executable
from store import get_store

_log = get_logger("executor")
HALT_FILE = ROOT / "HALT"


class RiskManager:
    def __init__(self, store, bankroll: float):
        self.store = store
        self.bankroll = bankroll

    def halted(self) -> bool:
        return HALT_FILE.exists()

    def write_halt(self, reason: str) -> None:
        HALT_FILE.write_text(f"{reason}\n")
        alerts.alert_halt(reason)

    def max_notional(self) -> float:
        return min(CONFIG["max_basket_notional"],
                   CONFIG["max_basket_frac"] * self.bankroll)

    def check_rate_limits(self) -> tuple[bool, str]:
        now = time.time()
        hour = self.store.executions_since(now - 3600)
        day = self.store.executions_since(now - 86400)
        placed_hour = [e for e in hour if e["status"] in ("FILLED", "UNWOUND")]
        placed_day = [e for e in day if e["status"] in ("FILLED", "UNWOUND")]
        if len(placed_hour) >= CONFIG["max_exec_per_hour"]:
            return False, "hourly execution cap reached"
        if len(placed_day) >= CONFIG["max_exec_per_day"]:
            return False, "daily execution cap reached"
        day_start = now - (now % 86400)
        loss = self.store.daily_realized_loss(day_start)
        if loss >= CONFIG["daily_loss_halt_frac"] * self.bankroll:
            return False, f"daily loss ${loss:.2f} exceeds cap"
        return True, ""

    def cap_size(self, result) -> float:
        """Reduce size so notional stays within the cap."""
        max_notional = self.max_notional()
        per_share = (result.gross_cost / result.size) if result.size else 1.0
        if per_share <= 0:
            return 0.0
        max_shares = max_notional / per_share
        return min(result.size, max_shares)


class Executor:
    def __init__(self, bankroll: float | None = None):
        self.store = get_store()
        cfg_bankroll = CONFIG.get("bankroll", 500)
        self.bankroll = bankroll if bankroll is not None else cfg_bankroll
        self.risk = RiskManager(self.store, self.bankroll)
        self.live = env_flag("LIVE")
        self.session = RateLimitedSession()
        self.client = None
        if self.live:
            self._init_client()

    def _init_client(self) -> None:
        try:
            from py_clob_client.client import ClobClient
            from py_clob_client.clob_types import ApiCreds
            host = CONFIG["clob_base"]
            creds = ApiCreds(
                api_key=os.environ["POLY_API_KEY"],
                api_secret=os.environ["POLY_API_SECRET"],
                api_passphrase=os.environ["POLY_API_PASSPHRASE"],
            )
            self.client = ClobClient(
                host, key=os.environ["POLY_PRIVATE_KEY"], chain_id=137,
                creds=creds)
            _log.info("py-clob-client initialized (LIVE)")
        except Exception as exc:
            _log.error("failed to init clob client: %s", exc)
            self.client = None

    # ---- main entry, called by scanner on an executable basket ----
    def maybe_execute(self, event: dict, result, books: dict) -> None:
        if self.risk.halted():
            _log.info("HALT present; skipping execution")
            return
        ok, reason = self.risk.check_rate_limits()
        if not ok:
            _log.info("risk gate blocked execution: %s", reason)
            if "loss" in reason:
                self.risk.write_halt(reason)
            return

        # Re-verify books immediately before firing.
        rate = result_rate(event, result)
        fresh_books = fetch_event_books(self.session, event, side=result.side)
        r2 = evaluate_basket(event, fresh_books, result.size, rate, result.side)
        if not is_executable(r2):
            _log.info("edge died on re-verify for %s (net now $%.2f); abort",
                      result.event_title[:40], r2.net_edge)
            return

        size = self.risk.cap_size(r2)
        if size < 1:
            _log.info("capped size <1 share; skipping")
            return
        r3 = evaluate_basket(event, fresh_books, size, rate, result.side)
        if not is_executable(r3):
            _log.info("edge died after size-capping; abort")
            return

        if not self.live:
            self._paper_execute(event, r3)
            return
        self._live_execute(event, r3, fresh_books)

    def _paper_execute(self, event, result) -> None:
        self.store.record_execution(
            result.event_id, result.event_title, result.side, result.size,
            result.n, "PAPER", result.net_edge, 0.0,
            [vars(l) for l in result.legs], note="LIVE!=1 simulated")
        alerts.alert_execution("PAPER", result.event_title, result.side,
                               result.size, result.net_edge, "(no order placed)")

    def _live_execute(self, event, result, books) -> None:
        if self.client is None:
            _log.error("LIVE set but clob client missing; aborting")
            return
        from py_clob_client.clob_types import OrderArgs, OrderType
        from py_clob_client.order_builder.constants import BUY, SELL

        filled_legs = []
        t_start = time.time()
        try:
            for leg in result.legs:
                args = OrderArgs(token_id=leg.token_id, price=_marketable_price(
                    books.get(leg.token_id), leg.avg_price),
                    size=result.size, side=BUY)
                signed = self.client.create_order(args)
                resp = self.client.post_order(signed, OrderType.FOK)
                if not _order_filled(resp):
                    raise LegFailure(leg, resp)
                filled_legs.append((leg, resp))
        except Exception as exc:
            _log.error("leg failed: %s -> unwinding %d filled legs",
                       exc, len(filled_legs))
            self._unwind(filled_legs, event, result, t_start)
            return

        self.store.record_execution(
            result.event_id, result.event_title, result.side, result.size,
            result.n, "FILLED", result.net_edge, result.net_edge,
            [vars(l) for l in result.legs], note="live FOK all legs")
        alerts.alert_execution("FILLED", result.event_title, result.side,
                               result.size, result.net_edge)

    def _unwind(self, filled_legs, event, result, t_start) -> None:
        from py_clob_client.clob_types import OrderArgs, OrderType
        from py_clob_client.order_builder.constants import SELL
        for leg, _ in filled_legs:
            if time.time() - t_start > CONFIG["partial_max_hold_sec"]:
                alerts.alert_unwind(result.event_title,
                                    "partial hold exceeded max; MANUAL CHECK")
            try:
                args = OrderArgs(token_id=leg.token_id, price=0.01,
                                 size=leg.filled, side=SELL)
                signed = self.client.create_order(args)
                self.client.post_order(signed, OrderType.FOK)
            except Exception as exc:
                _log.error("unwind leg failed: %s", exc)
                alerts.alert_unwind(result.event_title,
                                    f"unwind failed on {leg.outcome}: {exc}")
        self.store.record_execution(
            result.event_id, result.event_title, result.side, result.size,
            result.n, "UNWOUND", result.net_edge, -abs(result.total_fee),
            [vars(l) for l in result.legs], note="partial basket unwound")
        alerts.alert_unwind(result.event_title,
                            f"unwound {len(filled_legs)} filled legs")


class LegFailure(Exception):
    def __init__(self, leg, resp):
        self.leg = leg
        self.resp = resp
        super().__init__(f"leg {leg.outcome} not filled: {resp}")


def result_rate(event, result) -> float:
    # Recompute the conservative rate the same way the scanner does.
    import fees as fee_model
    tags = event.get("_tags") or []
    markets = event.get("_markets") or event.get("markets") or []
    rates = [fee_model.effective_rate(m, tags) for m in markets]
    return max(rates) if rates else fee_model.DEFAULT_RATE


def _marketable_price(book, avg_price) -> float:
    """A price that crosses the book for a FOK buy (cap at 0.999)."""
    return min(0.999, round(avg_price + 0.02, 3))


def _order_filled(resp) -> bool:
    if not isinstance(resp, dict):
        return False
    status = str(resp.get("status", "")).lower()
    return resp.get("success") is True or status in ("matched", "filled")
