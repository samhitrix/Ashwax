"""Every broker's login reaches the Alerts tab and Telegram: OK and FAILED, once per day."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import src.brokers.angel_one_auth as angel_auth
import src.brokers.kite_auth as kite_auth
import src.orchestrator as orch_mod
from src.infrastructure import login_alerts, operator_alerts
from src.notifications import EventKind
from src.notifications import notifier as notifier_mod
from src.notifications.events import NotificationEvent
from src.notifications.formatter import format_event

_IST = ZoneInfo("Asia/Kolkata")
TUESDAY_10AM = datetime(2026, 10, 13, 10, 0, tzinfo=_IST)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {"tab": [], "telegram": []}
    monkeypatch.setattr(
        operator_alerts,
        "raise_alert",
        lambda message, **kw: out["tab"].append((kw["source"], kw["tier"], message)) or True,
    )
    monkeypatch.setattr(
        notifier_mod, "notify", lambda kind, **kw: out["telegram"].append((kind, kw))
    )
    monkeypatch.setattr("src.notifications.notify", notifier_mod.notify)
    monkeypatch.setattr(login_alerts, "_now", lambda: TUESDAY_10AM)
    login_alerts._reset_for_testing()
    return out


def test_success_is_sent_once_a_day_to_both(sent: dict[str, list[Any]]) -> None:
    for _ in range(3):
        login_alerts.report_login("kite", True)
    assert [(s, t) for s, t, _ in sent["tab"]] == [("kite_login_ok", "INFO")]
    ((kind, payload),) = sent["telegram"]
    assert kind == EventKind.BROKER_LOGIN
    assert payload["broker"] == "kite" and payload["ok"] is True


def test_failure_then_recovery_each_send(sent: dict[str, list[Any]]) -> None:
    for ok in (True, False, False, True):
        login_alerts.report_login("flattrade", ok, "" if ok else "bad password")
    assert [(s, t) for s, t, _ in sent["tab"]] == [
        ("flattrade_login_ok", "INFO"),
        ("flattrade_token_invalid", "CRITICAL"),
        ("flattrade_login_ok", "INFO"),
    ]
    assert "bad password" in sent["tab"][1][2]
    assert "python -m src.brokers.flattrade_auth" in sent["tab"][1][2]


def test_each_broker_is_counted_separately(sent: dict[str, list[Any]]) -> None:
    for broker in ("kite", "angel_one", "flattrade"):
        login_alerts.report_login(broker, True)
    assert len(sent["telegram"]) == 3


@pytest.mark.parametrize(
    "when",
    [
        datetime(2026, 10, 17, 10, 0, tzinfo=_IST),  # Saturday
        datetime(2026, 10, 13, 7, 59, tzinfo=_IST),
        datetime(2026, 10, 13, 15, 31, tzinfo=_IST),
    ],
)
def test_quiet_outside_the_trading_morning_to_close(
    sent: dict[str, list[Any]], when: datetime
) -> None:
    assert login_alerts.report_login("kite", True, now=when) is True  # first after a restart
    assert login_alerts.report_login("kite", False, now=when) is False  # then quiet
    assert len(sent["telegram"]) == 1


def test_first_result_after_a_restart_is_sent_at_night(sent: dict[str, list[Any]]) -> None:
    # earlier: a 19:22 restart logged both brokers in and the operator heard nothing.
    night = datetime(2026, 10, 13, 19, 22, tzinfo=_IST)
    assert login_alerts.report_login("flattrade", True, now=night) is True
    assert login_alerts.report_login("kite", True, now=night) is True
    assert login_alerts.report_login("kite", True, now=night) is False
    assert len(sent["telegram"]) == 2
    # ...and it is not the day's message: 08:00 still tells you.
    morning = datetime(2026, 10, 14, 8, 0, tzinfo=_IST)
    assert login_alerts.report_login("kite", True, now=morning) is True


@pytest.mark.parametrize(("ok", "head"), [(True, "LOGIN OK"), (False, "LOGIN FAILED")])
def test_telegram_text(ok: bool, head: str) -> None:
    text = format_event(
        NotificationEvent(
            kind=EventKind.BROKER_LOGIN,
            is_paper=False,
            payload={"broker": "angel_one", "ok": ok, "detail": "Angel One reason"},
        )
    )
    assert f"ANGEL ONE {head}" in text
    assert ("Angel One reason" in text) is (not ok)
    assert "LLM" not in text


async def _one_check(loop: Any, shared: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    stop = asyncio.Event()

    async def _sleep(_s: float) -> None:
        stop.set()

    monkeypatch.setattr(orch_mod.asyncio, "sleep", _sleep)
    await asyncio.wait_for(loop(shared, stop), 5.0)


class _Broker:
    def set_access_token(self, _token: str) -> None:
        pass


@pytest.mark.parametrize("valid", [True, False])
async def test_kite_loop_reports_the_outcome(
    sent: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, valid: bool
) -> None:
    # auto_refresh validates and logs in itself: it returns a working token or raises.
    def _refresh(*_a: Any, **_k: Any) -> str:
        if valid:
            return "T"
        raise RuntimeError("fill('hunter2') timed out")

    monkeypatch.setenv("KITE_API_KEY", "k")
    monkeypatch.setattr(kite_auth, "auto_refresh", _refresh)
    await _one_check(orch_mod._kite_token_refresh_loop, {"kite_brokers": [_Broker()]}, monkeypatch)
    ((source, _tier, message),) = sent["tab"]
    assert source == ("kite_login_ok" if valid else "kite_token_invalid")
    assert "hunter2" not in message  # a browser error can echo what was typed


@pytest.mark.parametrize("fails", [False, True])
async def test_angel_loop_reports_the_outcome(
    sent: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    def _refresh(*_a: Any, **_k: Any) -> str:
        if fails:
            raise RuntimeError("expired")
        return "T"

    monkeypatch.setattr(angel_auth, "auto_refresh", _refresh)
    await _one_check(
        orch_mod._angel_token_refresh_loop, {"angel_brokers": [_Broker()]}, monkeypatch
    )
    assert sent["tab"][0][0] == ("angel_one_token_invalid" if fails else "angel_one_login_ok")


async def test_telegram_gets_it_even_right_after_a_restart() -> None:
    """The boot check runs inside the notifier's 60s quiet window and must not be swallowed."""
    from tests.unit.notifications.test_notifier import ThrottleConfig, _cfg, _FakeTransport

    transport = _FakeTransport()
    n = notifier_mod.Notifier(_cfg(throttle=ThrottleConfig(startup_quiet_seconds=60.0)), transport)
    await n._handle(
        NotificationEvent(
            kind=EventKind.BROKER_LOGIN, is_paper=False, payload={"broker": "kite", "ok": False}
        )
    )
    assert len(transport.sent) == 1
