"""GET /api/closed_positions: closed positions reflect process, not mode — live
(`trades`) and paper (`paper_trades`) closes are merged into one feed, each tagged
via `paper` so the UI can badge it, sorted by exit time across both sources.

The today-only date scoping lives in the SQL WHERE clause, so it isn't exercised by
these query-shape fakes (they return canned rows regardless of the date filter) —
verified separately against the real DB."""

from __future__ import annotations

from src.api import server


class _FakeTwoTablePool:
    def __init__(self, live_rows, paper_rows, ledger_rows=()):
        self._live_rows = live_rows
        self._paper_rows = paper_rows
        self._ledger_rows = list(ledger_rows)

    async def fetch(self, query, *_args):
        if "FROM trade_executions" in query:
            return self._ledger_rows
        if "FROM paper_trades" in query:
            return self._paper_rows
        return self._live_rows


def _row(symbol, exit_ts, pnl, partial_qty=0):
    return {
        "symbol": symbol,
        "direction": "long",
        "quantity": 10,
        "partial_qty_booked": partial_qty,
        "fill_price": 100.0,
        "exit_price": 101.0,
        "pnl_realized": pnl,
        "strategy_name": "orb_intraday_top",
        "entry_timestamp": exit_ts,
        "exit_timestamp": exit_ts,
    }


async def test_merges_live_and_paper_sorted_by_exit_time(monkeypatch):
    live_rows = [_row("RELIANCE", "2026-08-07T10:00:00", 50.0)]
    paper_rows = [_row("LT", "2026-08-07T10:36:07", -158.7)]
    monkeypatch.setattr(server, "_db_pool", _FakeTwoTablePool(live_rows, paper_rows))

    out = await server.get_closed_positions()

    symbols = [r["symbol"] for r in out]
    assert symbols == ["LT", "RELIANCE"]  # LT closed later → sorts first
    by_symbol = {r["symbol"]: r for r in out}
    assert by_symbol["LT"]["paper"] is True
    assert by_symbol["RELIANCE"]["paper"] is False


async def test_empty_when_no_pool(monkeypatch):
    monkeypatch.setattr(server, "_db_pool", None)
    assert await server.get_closed_positions() == []


async def test_quantity_is_original_size_after_a_partial(monkeypatch):
    """pnl_realized is the whole trade (last leg + partial), so quantity must be the
    original size — remaining 13 + 13 sold in the partial = 26 — not just the last leg
    (earlier SYMBOL showed qty 13 next to half its real P&L)."""
    paper_rows = [_row("STOCKE", "2026-09-24T12:07:12", 3624.28, partial_qty=13)]
    paper_rows[0]["quantity"] = 13
    monkeypatch.setattr(server, "_db_pool", _FakeTwoTablePool([], paper_rows))

    out = await server.get_closed_positions()

    assert out[0]["quantity"] == 26
    assert out[0]["pnl"] == 3624.28


async def test_scaled_out_trade_reports_avg_exit_legs_booked_and_charges(monkeypatch):
    """A trade that scaled out: `exitPrice` is only the last leg, so the row also carries
    every exit leg, the qty-weighted average exit, what the partials booked (already inside
    pnl) and total charges (gross = pnl + charges)."""
    row = _row("ABCX", "2026-01-05T15:00:00", -12.0, partial_qty=6)
    row.update(
        agent_trade_id="T1",
        quantity=4,
        exit_price=101.0,
        partial_pnl_booked=-3.0,
        charges_breakdown='{"stt": 5.5, "brokerage": 4.5}',
        exit_reason="SL Hit",
    )
    ledger = [
        {"trade_id": "T1", "quantity": 4, "price": 103.0},
        {"trade_id": "T1", "quantity": 2, "price": 98.0},
        {"trade_id": "T1", "quantity": 4, "price": 101.0},
    ]
    monkeypatch.setattr(server, "_db_pool", _FakeTwoTablePool([], [row], ledger))

    out = (await server.get_closed_positions())[0]

    assert out["quantity"] == 10
    assert out["pnl"] == -12.0
    assert out["partialPnlBooked"] == -3.0
    assert out["partialQtyBooked"] == 6
    assert out["charges"] == 10.0
    assert out["exitReason"] == "SL Hit"
    assert len(out["exits"]) == 3
    assert out["avgExitPrice"] == 101.2  # (412 + 196 + 404) / 10
    assert "_tid" not in out


async def test_avg_exit_falls_back_to_exit_price_without_a_complete_ledger(monkeypatch):
    """Older trades have no ledger legs, and a ledger missing a leg would give a wrong
    average: both fall back to the recorded exit price with no legs shown."""
    full = _row("ABCX", "2026-01-05T15:00:00", 10.0)
    full["agent_trade_id"] = "T1"
    partial = _row("DEFX", "2026-01-05T14:00:00", 5.0)
    partial["agent_trade_id"] = "T2"
    ledger = [{"trade_id": "T2", "quantity": 3, "price": 99.0}]  # only 3 of 10 shares
    monkeypatch.setattr(server, "_db_pool", _FakeTwoTablePool([], [full, partial], ledger))

    out = {r["symbol"]: r for r in await server.get_closed_positions()}

    for sym in ("ABCX", "DEFX"):
        assert out[sym]["avgExitPrice"] == 101.0
        assert out[sym]["exits"] == []
        assert out[sym]["charges"] is None


async def test_reports_tradebook_quantity_is_original_size_after_a_partial(monkeypatch):
    """Reports > Tradebook showed 13 for SYMBOL (26 bought, 13 sold in a partial) next to the
    whole-trade P&L of +3,624 -- its own query never read partial_qty_booked (earlier)."""
    paper_rows = [_row("STOCKE", "2026-09-24T12:07:12", 3624.28, partial_qty=13)]
    paper_rows[0]["quantity"] = 13
    paper_rows[0]["product"] = "CNC"
    paper_rows[0].update(charges_taxes=20.0, charges_breakdown={"brokerage": 20.0}, broker="kite")
    monkeypatch.setattr(server, "_db_pool", _FakeTwoTablePool([], paper_rows))

    out = await server._closed_history_rows("paper", "2026-09-24", "2026-09-24")

    equity = [r for r in out if r["symbol"] == "STOCKE"]
    assert equity[0]["quantity"] == 26
    assert equity[0]["pnl"] == 3624.28


class _FakeReportsPool:
    """Reports history: live `trades`, `paper_trades`, no options."""

    def __init__(self, live_rows, paper_rows):
        self._live_rows = live_rows
        self._paper_rows = paper_rows

    async def fetch(self, query, *_args):
        if "FROM options_positions" in query:
            return []
        if "FROM paper_trades" in query:
            return self._paper_rows
        return self._live_rows


def _history_row(symbol, exit_ts, pnl):
    row = _row(symbol, exit_ts, pnl)
    row.update(
        product="CNC", charges_taxes=1.0, charges_breakdown={"brokerage": 1.0}, broker="kite"
    )
    return row


async def test_reports_all_mode_merges_live_and_paper_tagged_and_sorted(monkeypatch):
    live = [_history_row("ABCX", "2026-01-05 10:00:00", 50.0)]
    paper = [_history_row("DEFX", "2026-01-06 10:00:00", -20.0)]
    monkeypatch.setattr(server, "_db_pool", _FakeReportsPool(live, paper))

    out = await server._closed_history_rows("all", "2026-01-01", "2026-01-07")

    assert [(r["symbol"], r["paper"]) for r in out] == [("DEFX", True), ("ABCX", False)]
    only_live = await server._closed_history_rows("live", "2026-01-01", "2026-01-07")
    assert [r["symbol"] for r in only_live] == ["ABCX"]


async def test_reports_rejects_unknown_mode(monkeypatch):
    import pytest
    from fastapi import HTTPException

    monkeypatch.setattr(server, "_db_pool", _FakeReportsPool([], []))
    with pytest.raises(HTTPException):
        await server._closed_history_rows("both", None, None)
