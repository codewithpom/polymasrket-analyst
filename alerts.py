"""Alerting: Telegram bot when TG_BOT_TOKEN/TG_CHAT_ID are set, else alerts.log."""
from __future__ import annotations

import os

import requests

from common import LOG_DIR, get_logger, iso_now

_log = get_logger("alerts")
_ALERT_FILE = LOG_DIR / "alerts.log"

_TG_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
_TG_CHAT = os.environ.get("TG_CHAT_ID", "").strip()


def _write_file(msg: str) -> None:
    with open(_ALERT_FILE, "a") as f:
        f.write(f"{iso_now()}  {msg}\n")


def send(msg: str) -> bool:
    """Send an alert. Returns True on delivery (Telegram or file)."""
    _log.info("ALERT %s", msg.replace("\n", " | "))
    if _TG_TOKEN and _TG_CHAT:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{_TG_TOKEN}/sendMessage",
                json={"chat_id": _TG_CHAT, "text": msg,
                      "disable_web_page_preview": True},
                timeout=15,
            )
            r.raise_for_status()
            return True
        except requests.RequestException as exc:
            _log.warning("Telegram send failed (%s); falling back to file", exc)
    _write_file(msg)
    return True


def alert_opportunity(result, executable: bool, source: str) -> None:
    lines = [
        f"{'🟢 EXECUTABLE' if executable else '🔎 NEAR'} negRisk {result.side} basket",
        f"Event: {result.event_title}",
        f"N={result.n}  size={result.size:g}  source={source}",
        f"Gross cost ${result.gross_cost:.2f} + fees ${result.total_fee:.2f} "
        f"vs payout ${result.payout:.2f}",
        f"NET EDGE ${result.net_edge:+.2f} ({result.net_edge_frac*100:+.2f}%)",
    ]
    for leg in result.legs:
        lines.append(
            f"  • {leg.outcome[:28]:28s} {leg.filled:g}@{leg.avg_price:.4f} "
            f"fee ${leg.fee:.3f}"
        )
    send("\n".join(lines))


def alert_execution(status: str, event_title: str, side: str, size: float,
                    net_edge: float, note: str = "") -> None:
    send(f"⚙️ EXECUTION {status}: {side} {event_title} size={size:g} "
         f"net=${net_edge:+.2f} {note}")


def alert_unwind(event_title: str, note: str) -> None:
    send(f"⚠️ UNWIND {event_title}: {note}")


def alert_staleness(component: str, seconds: float) -> None:
    send(f"⏰ STALE: {component} has not updated in {seconds:.0f}s")


def alert_halt(reason: str) -> None:
    send(f"🛑 HALT triggered: {reason}")


def alert_daily_summary(summary: dict) -> None:
    send("📊 Daily summary\n" + "\n".join(f"{k}: {v}" for k, v in summary.items()))
