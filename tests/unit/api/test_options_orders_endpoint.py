"""Dashboard API: /api/options/orders -- the Options Trading Orders tab (made-up values)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from src.api import server

_IST = ZoneInfo("Asia/Kolkata")
_TODAY_0930 = datetime.now(_IST).replace(hour=9, minute=30, second=0, microsecond=0)


class _FakePool:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        return self._rows


class _FakeKite:
    def __init__(self, ticks: dict[str, dict[str, float]]) -> None:
        self._ticks = ticks

    def ltp(self, symbols: list[str]) -> dict[str, dict[str, float]]:
        return self._ticks


def _row(
    pid: str,
    symbol: str,
    *,
    is_paper: bool,
    exec_broker: str | None = None,
    adjustments: int = 0,
    opened: datetime = _TODAY_0930,
) -> dict[str, Any]:
    leg = {
        "tradingsymbol": symbol,
        "instrument_type": "CE",
        "strike": 100.0,
        "direction": "SELL",
        "lots": 1,
        "lot_size": 10,
        "premium": 40.0,
    }
    return {
        "position_id": pid,
        "legs": json.dumps({"income": [leg]}),
        "opened_at": opened,
        "closed_at": None,
        "exit_reason": None,
        "is_paper": is_paper,
        "adjustments_count": adjustments,
        "exec_broker": exec_broker,
    }


@pytest.mark.asyncio
async def test_orders_carry_broker_ltp_and_adjusted_flag(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("BROKER", "angel_one")
    rows = [
        _row(
            "LIVE1",
            "NFO:TESTA100CE",
            is_paper=False,
            exec_broker="angel_one",
            opened=_TODAY_0930 + timedelta(minutes=30),
        ),
        _row("PAPER1", "BFO:TESTB100CE", is_paper=True, adjustments=1),
    ]
    monkeypatch.setattr(server, "_db_pool", _FakePool(rows))
    monkeypatch.setattr(
        server, "_kite", lambda: _FakeKite({"NFO:TESTA100CE": {"last_price": 33.5}})
    )

    out = await server.get_options_orders()

    live, paper = out["orders"]  # newest first
    assert live["positionId"] == "LIVE1" and live["broker"] == "angel_one"
    assert live["ltp"] == 33.5 and live["exchange"] == "NSE"
    assert paper["broker"] == "kite"  # charges.json paper_rates_broker
    assert paper["ltp"] is None and paper["exchange"] == "BSE"
    assert out["adjusted"] == ["PAPER1"]


@pytest.mark.asyncio
async def test_no_pool_returns_empty(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(server, "_db_pool", None)
    assert await server.get_options_orders() == {"orders": [], "adjusted": []}


@pytest.mark.asyncio
async def test_carried_position_shows_only_todays_orders(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A desk position opened on an earlier day: its old entry is not in today's book, its exit
    placed today is (with the whole leg's P&L)."""
    row = _row("CARRY1", "NFO:TESTC100CE", is_paper=True, opened=_TODAY_0930 - timedelta(days=5))
    leg = json.loads(row["legs"])["income"][0] | {"exit_premium": 25.0}
    row["legs"] = json.dumps({"income": [leg]})
    row["closed_at"] = _TODAY_0930 + timedelta(hours=2)
    monkeypatch.setattr(server, "_db_pool", _FakePool([row]))
    monkeypatch.setattr(server, "_kite", lambda: _FakeKite({}))

    out = await server.get_options_orders()

    assert [o["kind"] for o in out["orders"]] == ["exit"]
    assert out["orders"][0]["legPnl"] == pytest.approx(150.0)  # (40 - 25) * 10, short leg


@pytest.mark.asyncio
async def test_open_carried_position_has_no_orders_today(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    row = _row("CARRY2", "NFO:TESTD100CE", is_paper=True, opened=_TODAY_0930 - timedelta(days=5))
    monkeypatch.setattr(server, "_db_pool", _FakePool([row]))
    monkeypatch.setattr(server, "_kite", lambda: _FakeKite({}))
    assert (await server.get_options_orders())["orders"] == []


@pytest.mark.asyncio
async def test_ltp_off_skips_the_price_lookup(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The toast loop asks with ltp=0: same orders, no broker price call at all."""
    monkeypatch.setenv("BROKER", "angel_one")
    rows = [_row("PAPER1", "BFO:TESTB100CE", is_paper=True)]
    monkeypatch.setattr(server, "_db_pool", _FakePool(rows))

    def _no_kite():  # type: ignore[no-untyped-def]
        raise AssertionError("price lookup must not run with ltp=0")

    monkeypatch.setattr(server, "_kite", _no_kite)
    monkeypatch.setattr(server, "_access", _no_kite)

    out = await server.get_options_orders(ltp=False)

    assert [o["positionId"] for o in out["orders"]] == ["PAPER1"]
    assert out["orders"][0]["ltp"] is None
