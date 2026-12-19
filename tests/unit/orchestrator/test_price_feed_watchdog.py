"""Tests for src.orchestrator._price_feed_watchdog_check.

Found live earlier every broker price call failed all session (stale Kite token in the
trading brokers, Flattrade logged out), login health said OK, and nobody was told.
"""

from __future__ import annotations

from typing import Any

import src.orchestrator as orch_mod


class _Broker:
    def __init__(self, ok: bool) -> None:
        self.ok = ok

    async def get_ltp(self, symbols: list[str]) -> dict[str, float]:
        if not self.ok:
            raise RuntimeError("Incorrect `api_key` or `access_token`.")
        return {s: 100.0 for s in symbols}


def _alerts(monkeypatch) -> list[tuple[str, str]]:  # type: ignore[no-untyped-def]
    sent: list[tuple[str, str]] = []
    from src.infrastructure import operator_alerts

    monkeypatch.setattr(
        operator_alerts,
        "raise_alert",
        lambda message, *, source, tier="CRITICAL", **_k: sent.append((tier, message)) or True,
    )
    return sent


async def test_alerts_once_after_five_minutes_blind(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    sent = _alerts(monkeypatch)
    state: dict[str, Any] = {}
    brokers = [_Broker(False), _Broker(False)]
    for minute in range(4):
        await orch_mod._price_feed_watchdog_check(brokers, state, now_s=minute * 60.0)
    assert sent == []  # 3 min blind: not yet
    for minute in range(5, 9):
        await orch_mod._price_feed_watchdog_check(brokers, state, now_s=minute * 60.0)
    assert [t for t, _m in sent] == ["CRITICAL", "CRITICAL"]  # one per blind broker, once
    assert all("NO LIVE PRICES" in m for _t, m in sent)


async def test_one_dead_broker_alerts_even_if_another_works(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # A dead live broker behind a working paper feed would fail every live order silently.
    sent = _alerts(monkeypatch)
    state: dict[str, Any] = {}
    for minute in range(10):
        await orch_mod._price_feed_watchdog_check(
            [_Broker(False), _Broker(True)], state, now_s=minute * 60.0
        )
    assert len(sent) == 1


async def test_working_brokers_never_alert(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    sent = _alerts(monkeypatch)
    state: dict[str, Any] = {}
    for minute in range(10):
        await orch_mod._price_feed_watchdog_check([_Broker(True)], state, now_s=minute * 60.0)
    assert sent == []


async def test_recovery_is_announced(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    sent = _alerts(monkeypatch)
    state: dict[str, Any] = {}
    dead = [_Broker(False)]
    for minute in range(7):
        await orch_mod._price_feed_watchdog_check(dead, state, now_s=minute * 60.0)
    dead[0].ok = True
    await orch_mod._price_feed_watchdog_check(dead, state, now_s=480.0)
    assert [t for t, _m in sent] == ["CRITICAL", "INFO"]
    assert "back" in sent[1][1]
