"""Tell the operator whether each broker's login worked: Alerts tab + Telegram.

One message per broker per trading day for OK and one for FAILED; it repeats only when the
outcome changes or the process restarts. Quiet on non-trading days and outside 08:00 IST to
the regular close, when nothing can be traded anyway -- except the first result after a
(re)start, which is always sent: the operator who just restarted wants to know (user,
earlier: a 19:22 restart logged both brokers in and said nothing).
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

from src.infrastructure import operator_alerts
from src.market import sessions
from src.market.calendar import is_trading_day

_LOG = logging.getLogger(__name__)
_FROM_MINUTES = 8 * 60  # 08:00 IST
_BROKERS = {  # broker -> (name shown, manual login command)
    "kite": ("Kite", "python -m src.brokers.kite_auth"),
    "angel_one": ("Angel One", "python -m src.brokers.angel_one_auth"),
    "flattrade": ("Flattrade", "python -m src.brokers.flattrade_auth"),
}
_SENT: dict[str, tuple[date | None, bool]] = {}


def _now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Kolkata"))


def report_login(broker: str, ok: bool, detail: str = "", *, now: datetime | None = None) -> bool:
    """Send "login OK" or "login FAILED" for `broker`.

    Args:
        broker: "kite", "angel_one" or "flattrade".
        ok: whether the session is usable.
        detail: why it failed. Never pass raw browser errors: they can echo typed secrets.
        now: current IST time (defaults to the clock).

    Returns:
        True if a message was sent; False if already sent today or outside the window.
        Never raises.
    """
    try:
        now = now or _now()
        minutes = now.hour * 60 + now.minute
        in_window = is_trading_day(now.date()) and (
            _FROM_MINUTES <= minutes <= sessions.minutes(sessions.regular_close())
        )
        if not in_window and broker in _SENT:
            return False
        if in_window and _SENT.get(broker) == (now.date(), ok):
            return False
        # A restart message outside the window is not the day's message: a 03:00 restart that
        # says "failed" must not silence the 08:00 "failed" when it is still dead.
        _SENT[broker] = (now.date() if in_window else None, ok)

        from src.notifications import EventKind, notify

        label, command = _BROKERS[broker]
        message = (
            f"{label} login OK for today"
            if ok
            else f"{label} login failed -- no {label} orders or data until you log in: "
            f"{command}. {detail}".rstrip()
        )
        operator_alerts.raise_alert(
            message,
            source=f"{broker}_login_ok" if ok else f"{broker}_token_invalid",
            display={
                "mode": "SYSTEM",
                "title": f"{broker.replace('_', ' ').title()} login {'OK' if ok else 'failed'}",
                "reason": "The session is ready for today." if ok else message,
            },
            tier="INFO" if ok else "CRITICAL",
            dedupe_seconds=0.0,  # once per day is enforced here
            push=False,
        )
        notify(
            EventKind.BROKER_LOGIN,
            is_paper=False,
            broker=broker,
            ok=ok,
            detail=detail,
            command=command,
            _dashboard_done=True,
        )
        return True
    except Exception as exc:  # noqa: BLE001 -- reporting must never break a login loop
        _LOG.warning("broker_login_report_failed broker=%s err=%r", broker, exc)
        return False


def _reset_for_testing() -> None:
    _SENT.clear()
