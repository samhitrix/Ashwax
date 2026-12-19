"""Plain-language wording and LIVE/PAPER tagging for dashboard alerts. Made-up symbols and values."""

from __future__ import annotations

import json
from typing import Any

import pytest
from src.infrastructure import alert_display as ad
from src.notifications.events import EventKind, NotificationEvent, Segment


@pytest.fixture(autouse=True)
def _registry(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    path = tmp_path / "registry.json"
    path.write_text(
        json.dumps(
            {
                "strategies": [
                    {"name": "llm_intraday_agent", "execution_mode": "live"},
                    {"name": "llm_swing_agent", "execution_mode": "paper"},
                ]
            }
        )
    )
    monkeypatch.setattr(ad, "_REGISTRY_PATH", path)
    return path


def _funnel(outcome: str, reason: str, detail: str = "", stage: str = "entry_check") -> Any:
    return NotificationEvent(
        EventKind.LLM_FUNNEL,
        is_paper=True,
        symbol="FOOCO",
        payload={
            "agent": "llm_intraday_agent",
            "stage": stage,
            "outcome": outcome,
            "reason": reason,
            "detail": detail,
        },
    )


def test_drift_is_explained_with_both_prices() -> None:
    reason, details = ad.plain_reason(
        "entry_drift", "entry_drift 0.79% > 0.40% (close 100.40 vs idea 101.50)"
    )
    assert reason == "Price moved 0.79% away from the idea price. The limit is 0.40%."
    assert details == {"Idea": "₹101.50", "Last price": "₹100.40"}


def test_known_and_unknown_codes() -> None:
    assert ad.plain_reason("already_traded_today")[0] == "This stock was already traded today."
    assert ad.plain_reason("some_new_code")[0] == "Some new code."


def test_expired_idea_uses_its_last_step_and_the_agents_real_mode() -> None:
    d = ad.from_event(
        _funnel(
            "expired",
            "ttl_expired",
            "idea aged 18 min (ttl 15) without an entry; 3 price check(s) done; last step: 09:58:30 "
            "entry_check/waiting: entry_drift - entry_drift 0.79% > 0.40% (close 100.40 vs idea 101.50)",
        )
    )
    assert d["mode"] == "LIVE"  # the event itself says is_paper=True
    assert d["segment"] == "INTRADAY"
    assert d["title"] == "FOOCO trade idea expired, no order placed"
    assert d["reason"] == "Price moved 0.79% away from the idea price. The limit is 0.40%."
    assert d["details"] == {
        "Idea": "₹101.50",
        "Last price": "₹100.40",
        "Waited": "18 min",
        "Strategy": "LLM Intraday",
    }


def test_expired_after_already_traded() -> None:
    d = ad.from_event(
        _funnel(
            "expired",
            "ttl_expired",
            "idea aged 18 min (ttl 15) without an entry; last step: 09:55:08 execution/refused: already_traded_today",
        )
    )
    assert d["title"] == "FOOCO trade idea expired, no new order placed"
    assert d["reason"] == "This stock was already traded today."


@pytest.mark.parametrize("content", ["{not json", json.dumps({"strategies": []})])
def test_no_mode_tag_when_the_registry_cannot_say(_registry, content: str) -> None:  # type: ignore[no-untyped-def]
    _registry.write_text(content)
    d = ad.from_event(_funnel("refused", "already_traded_today"))
    assert "mode" not in d and d["title"] == "FOOCO trade idea refused"


def test_order_rejected() -> None:
    ev = NotificationEvent(
        EventKind.ENTRY_REJECTED,
        is_paper=False,
        symbol="FOOCO",
        segment=Segment.INTRADAY,
        payload={"note": "insufficient funds"},
    )
    assert ad.from_event(ev) == {
        "mode": "LIVE",
        "segment": "INTRADAY",
        "title": "FOOCO order rejected by the broker",
        "reason": "insufficient funds",
    }


def test_llm_health_is_system_and_readable() -> None:
    ev = NotificationEvent(
        EventKind.LLM_HEALTH,
        is_paper=True,
        payload={
            "trigger": "evening",
            "overall": "DEGRADED",
            "failures": [
                "provider gemini (some-model): ERROR — ServerError: 504 DEADLINE_EXCEEDED. {'error': {'code': 504}}"
            ],
        },
    )
    assert ad.from_event(ev) == {
        "mode": "SYSTEM",
        "title": "Gemini AI did not answer the evening check",
        "reason": "The request timed out (error 504).",
    }


def test_strategy_error_mode_comes_from_the_registry_when_it_can() -> None:
    ev = NotificationEvent(
        EventKind.STRATEGY_ERROR,
        is_paper=True,
        segment=Segment.SWING,
        payload={"strategy": "llm_swing_agent"},
    )
    d = ad.from_event(ev)
    assert d["mode"] == "PAPER" and d["segment"] == "SWING"
    assert d["title"] == "LLM Swing could not look for trades"


def test_hardcoded_paper_flag_alone_is_not_trusted() -> None:
    ev = NotificationEvent(EventKind.STRATEGY_ERROR, is_paper=True, payload={"reason": "boom"})
    assert "mode" not in ad.from_event(ev)


def test_shouting_title_is_calmed() -> None:
    ev = NotificationEvent(
        EventKind.STRATEGY_ERROR,
        is_paper=False,
        payload={
            "title": "POSITION OPEN, NO BROKER STOP: FOOCO",
            "strategy": "TRD-1",
            "reason": "stop refused",
        },
    )
    d = ad.from_event(ev)
    assert d == {
        "mode": "LIVE",
        "title": "Position open, no broker stop: FOOCO",
        "reason": "stop refused",
    }


def test_hook_supplied_display_wins() -> None:
    ev = NotificationEvent(
        EventKind.STRATEGY_ERROR,
        is_paper=False,
        payload={"display": {"title": "t"}},
    )
    assert ad.from_event(ev) == {"title": "t"}


def test_broken_event_never_raises() -> None:
    assert ad.from_event(object()) == {}  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("symbol", "broker", "title", "segment", "details", "action"),
    [
        (
            "FOO26D2212500PE",
            "flattrade",
            "Unmanaged FOO position",
            "OPTIONS",
            {"Leg": "12500 PE", "Expiry": "22 Dec"},
            "Check it on Flattrade.",
        ),
        (
            "FOO26DEC12500PE",
            "kite",
            "Unmanaged FOO position",
            "OPTIONS",
            {"Leg": "12500 PE", "Expiry": "Dec"},
            "Check it on Kite.",
        ),
        (
            "BARCO",
            "angel_one",
            "Unmanaged BARCO position",
            "INTRADAY",
            None,
            "Check it on Angel One.",
        ),
    ],
)
def test_unmanaged(symbol, broker, title, segment, details, action) -> None:  # type: ignore[no-untyped-def]
    d = ad.unmanaged(symbol, broker)
    assert (d["mode"], d["title"], d["segment"], d.get("details"), d["action"]) == (
        "LIVE",
        title,
        segment,
        details,
        action,
    )


def test_desk_opened() -> None:
    assert ad.for_desk_text(
        "Seller desk FOO bull_put_spread: entered 3 lot(s) -- wing narrowed to fit budget (1-lot max loss now Rs1,234)",
        "PAPER",
    ) == {
        "mode": "PAPER",
        "segment": "OPTIONS",
        "title": "FOO bull put spread opened, 3 lots",
        "reason": "The protective strike was moved closer to fit the risk budget.",
        "details": {"Max loss per lot": "₹1,234", "Strategy": "Seller Desk"},
    }


def test_desk_not_opened_on_position_cap() -> None:
    d = ad.for_desk_text(
        "Seller desk FOO bear_call_spread: not entered -- seller_desk_crm_precheck_blocked underlying=NSE:FOO "
        "strategy=x gate=G7 reason=options (paper) open positions 3 >= cap 3 -- LLM not called",
        "PAPER",
    )
    assert d["title"] == "FOO bear call spread not opened"
    assert d["reason"] == "Already 3 options positions open, and the limit is 3."


def test_desk_no_entry_for_an_hour() -> None:
    d = ad.for_desk_text(
        "Seller desk (paper) NSE:FOO: no entry for 61 min, 16 cycles refused today. Last reason: "
        "seller_desk_crm_precheck_blocked gate=G7 reason=options (paper) open positions 3 >= cap 3 -- LLM not called",
        "PAPER",
    )
    assert d["title"] == "No FOO entry for 61 minutes"
    assert d["details"] == {"Refused today": "16 times", "Strategy": "Seller Desk"}


def test_desk_text_it_does_not_recognise_still_gets_its_tag() -> None:
    assert ad.for_desk_text("something new", "LIVE") == {"mode": "LIVE", "segment": "OPTIONS"}
