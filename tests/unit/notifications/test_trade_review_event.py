"""Daily trade review message: Telegram wording and the Alerts-tab card. All names and rupees are made up."""

from __future__ import annotations

import pytest
from src.infrastructure import operator_alerts as oa
from src.infrastructure.alert_system import AlertManager, AlertTier
from src.notifications.config import NotificationConfig, ThrottleConfig, TransportConfig
from src.notifications.events import EventKind, NotificationEvent
from src.notifications.notifier import Notifier

_PAYLOAD = {
    "date": "2026-01-05",
    "days": 20,
    "stuck_intents": 3,
    "modes": {
        "live": {
            "day_total": 120.0,
            "day_trades": 2,
            "window_total": 900.0,
            "top": [["alpha_strat", 700.0], ["beta_strat", 200.0]],
            "cost_flags": [],
            "late_exits": 0,
            "no_stop": 0,
        },
        "paper": {
            "day_total": -50.0,
            "day_trades": 4,
            "window_total": 4000.0,
            "top": [["gamma_strat", 4000.0]],
            "cost_flags": ["gamma_strat"],
            "late_exits": 1,
            "no_stop": 0,
        },
    },
}


class _Transport:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str) -> tuple[bool, str]:
        self.sent.append(text)
        return True, ""

    async def aclose(self) -> None:
        pass


def _cfg() -> NotificationConfig:
    return NotificationConfig(
        enabled=True,
        include_paper=True,
        include_live=True,
        bot_token="T",
        chat_id="C",
        events=None,
        throttle=ThrottleConfig(startup_quiet_seconds=0.0),
        transport=TransportConfig(),
        queue_max_size=50,
    )


@pytest.fixture
def mgr():
    oa._reset_for_testing()
    m = AlertManager()
    oa.configure(m)
    yield m
    oa._reset_for_testing()


@pytest.mark.asyncio
async def test_review_goes_to_telegram_and_to_the_alerts_tab_without_a_chime(mgr) -> None:
    tr = _Transport()
    ev = NotificationEvent(EventKind.TRADE_REVIEW, is_paper=True, payload=_PAYLOAD)

    await Notifier(_cfg(), tr)._handle(ev)

    assert len(tr.sent) == 1
    text = tr.sent[0]
    assert "TRADE REVIEW 2026-01-05" in text
    assert "alpha_strat: Rs 700" in text
    assert "Costs too high: gamma_strat" in text
    assert "stuck over 24h: 3" in text
    active = mgr.active()
    assert len(active) == 1
    assert active[0].tier == AlertTier.INFO  # a daily report must not chime
    assert active[0].display["title"] == "Trade review 2026-01-05"
    assert active[0].display["details"]["Live worst"] == "alpha_strat Rs 700"


@pytest.mark.asyncio
async def test_review_with_only_one_mode_and_no_flags_still_formats(mgr) -> None:
    payload = {**_PAYLOAD, "stuck_intents": 0, "modes": {"live": _PAYLOAD["modes"]["live"]}}
    tr = _Transport()

    await Notifier(_cfg(), tr)._handle(
        NotificationEvent(EventKind.TRADE_REVIEW, is_paper=True, payload=payload)
    )

    assert "PAPER" not in tr.sent[0]
    assert "Costs too high" not in tr.sent[0]
    assert "stuck" not in tr.sent[0]
