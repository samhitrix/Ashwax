"""Intraday (same-day) vs NRML (carry) risk buckets, NRML 1-lot fallback, and visible desk failures
(the design notes)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest
import src.options.seller_desk as sd
from src.options.greeks_monitor import PortfolioGreeks
from src.options.seller_desk import estimate_economics, evaluate_and_size, is_same_day_position

from tests.unit.options.test_seller_desk import (
    _IST,
    _budget,
    _desk,
    _FakeExecutor,
    _FakeRepo,
    _open_pos,
    _rich_chain,
)


def _intraday(pos):  # type: ignore[no-untyped-def]
    pos.strategy_type = "options_intraday_short_premium2"
    return pos


def test_classifier_same_day_vs_carry() -> None:
    chain = _rich_chain()
    carry = _open_pos(chain, "C")
    assert not is_same_day_position(carry)
    assert is_same_day_position(_intraday(_open_pos(chain, "I")))
    mis = _open_pos(chain, "M")
    mis.income_legs = [replace(lg, product="INTRADAY") for lg in mis.income_legs]
    mis.protection_legs = [replace(lg, product="INTRADAY") for lg in mis.protection_legs]
    assert is_same_day_position(mis)


def test_greeks_budget_counts_carry_only() -> None:
    chain = _rich_chain()
    desk, _ = _desk(chain)
    desk._spot["NIFTY"] = 24000.0
    carry = _open_pos(chain, "C")
    carry.entry_greeks = PortfolioGreeks(net_gamma=0.1)
    intra = _intraday(_open_pos(chain, "I"))
    intra.entry_greeks = PortfolioGreeks(net_gamma=5.0)
    desk.positions.update({"C": carry, "I": intra})
    assert desk.portfolio_greeks().net_gamma == pytest.approx(0.1 * 24000.0**2 / 100.0)
    assert desk.portfolio_greeks(include_same_day=True).net_gamma == pytest.approx(
        5.1 * 24000.0**2 / 100.0
    )


def test_greeks_advisory_never_names_an_intraday_position(caplog: pytest.LogCaptureFixture) -> None:
    chain = _rich_chain()
    desk, _ = _desk(chain)
    desk._spot["NIFTY"] = 24000.0
    intra = _intraday(_open_pos(chain, "I"))
    intra.entry_greeks = PortfolioGreeks(net_gamma=1e6)  # would breach any budget
    desk.positions["I"] = intra
    with caplog.at_level("WARNING", logger="options.seller_desk"):
        desk._log_greeks_advisories()
    assert not any("seller_desk_greeks_" in r.message for r in caplog.records)


@pytest.mark.parametrize(
    "cfg,paper,live",
    [({}, 2, 2), ({"min_lots_one_lot_fallback": {"paper": True, "live": False}}, 1, 2)],
)
def test_min_lots_for_mode(
    monkeypatch: pytest.MonkeyPatch, cfg: dict[str, Any], paper: int, live: int
) -> None:
    monkeypatch.setattr(sd._seller_settings, "portfolio_risk", lambda *a, **k: cfg)
    assert sd.SellerDesk._min_lots_for(True) == paper
    assert sd.SellerDesk._min_lots_for(False) == live


async def _size(capital: float, min_lots: int | None, notes: list[str] | None = None):  # type: ignore[no-untyped-def]
    return await evaluate_and_size(
        strategy_type="bull_put_spread",
        chain=_rich_chain(),
        options_capital=capital,
        risk_per_trade_pct=1.0,
        full_risk_per_trade_pct=1.0,
        margin_safety_pct=0.9,
        available_margin=10_000_000.0,
        current_greeks=PortfolioGreeks(),
        greeks_budget=_budget(),
        dte_value=28,
        min_rom_pct=0.0,
        executor=_FakeExecutor(),
        min_lots=min_lots,
        notes=notes,
    )


async def test_one_lot_fallback_trades_one_lot_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sd, "_WIDTH_CAPPED_TYPES", frozenset()
    )  # isolate the fallback from narrowing
    from src.options.structure_builder import build_structure

    chain = _rich_chain()
    p, i = build_structure("bull_put_spread", chain, lots=1)
    loss_1lot, *_ = estimate_economics("bull_put_spread", p, i, chain.lot_size, 1)
    capital = loss_1lot * 1.5 * 100.0  # 1% budget = 1.5 lots
    assert await _size(capital, None) is None  # default MIN_LOTS=2: refused, as before
    notes: list[str] = []
    result = await _size(capital, 1, notes)
    assert result is not None and result[2] == 1
    assert any("1-lot fallback" in m for m in notes)


async def test_seed_failure_raises_an_operator_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    raised: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "src.infrastructure.operator_alerts.raise_alert",
        lambda msg, **k: raised.append((msg, k.get("source", ""))) or True,
    )
    repo = _FakeRepo()

    async def _boom(*a, **k):  # type: ignore[no-untyped-def]
        raise RuntimeError("db down")

    repo.realized_pnl_closed_on = _boom  # type: ignore[method-assign]
    desk, _ = _desk(_rich_chain(), repo=repo)
    await desk.restore_positions()
    assert any(src == "seller_desk_realized_seed_failed" for _, src in raised)


class _StatusRepo(_FakeRepo):
    def __init__(self) -> None:
        super().__init__()
        self.saved: list[tuple] = []

    async def save_desk_status(self, day, underlying, book, st):  # type: ignore[no-untyped-def]
        self.saved.append((day, underlying, book, dict(st)))


async def test_no_trade_status_is_saved_and_alerts_once_after_an_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raised: list[str] = []
    monkeypatch.setattr(
        "src.infrastructure.operator_alerts.raise_alert",
        lambda msg, **k: raised.append(msg) or True,
    )
    repo = _StatusRepo()
    desk, _ = _desk(_rich_chain(), repo=repo)
    t0 = datetime(2026, 11, 30, 9, 35, tzinfo=_IST)
    why = "seller_desk_no_trade_reason strategy=bear_call_spread reason=sizing_rejected detail=sized lots=1"
    for minutes in (0, 30, 61, 90):
        await desk._record_cycle_outcome("NSE:NIFTY", None, [why], t0 + timedelta(minutes=minutes))
    last = repo.saved[-1][3]
    assert last["refused_cycles"] == 4 and last["last_reason"] == why and last["alerted"] is True
    assert len(raised) == 1 and "no entry for 61 min" in raised[0]


async def test_already_open_underlying_is_not_counted_as_a_refusal() -> None:
    repo = _StatusRepo()
    desk, _ = _desk(_rich_chain(), repo=repo)
    t0 = datetime(2026, 11, 30, 9, 35, tzinfo=_IST)
    await desk._record_cycle_outcome(
        "NSE:BANKNIFTY", None, ["seller_desk_already_open underlying=NSE:BANKNIFTY"], t0
    )
    assert repo.saved[-1][3]["refused_cycles"] == 0


_OOB = (
    "seller_desk_no_trade_reason strategy=bear_call_spread reason=expiry_out_of_band "
    "underlying=NSE:BANKNIFTY nearest_expiry_dte=25 band=(10,18)"
)


async def test_waiting_for_expiry_window_is_not_a_refusal_and_never_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raised: list[str] = []
    monkeypatch.setattr(
        "src.infrastructure.operator_alerts.raise_alert",
        lambda msg, **k: raised.append(msg) or True,
    )
    repo = _StatusRepo()
    desk, _ = _desk(_rich_chain(), repo=repo)
    t0 = datetime(2026, 12, 4, 9, 35, tzinfo=_IST)  # a Friday
    for minutes in (0, 61, 120):
        await desk._record_cycle_outcome(
            "NSE:BANKNIFTY", None, [_OOB], t0 + timedelta(minutes=minutes)
        )
    last = repo.saved[-1][3]
    assert last["refused_cycles"] == 0 and raised == []
    # 25 days out, band top 18 -> enters the band in 7 days = Fri 11 Dec
    assert last["last_reason"].startswith("waiting:") and "opens ~11 Dec" in last["last_reason"]


async def test_kill_switch_pause_is_not_a_refusal_and_never_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raised: list[str] = []
    monkeypatch.setattr(
        "src.infrastructure.operator_alerts.raise_alert",
        lambda msg, **k: raised.append(msg) or True,
    )
    repo = _StatusRepo()
    desk, _ = _desk(_rich_chain(), repo=repo)
    killed = "seller_desk_entries_blocked underlying=NSE:XIDX reason=OPTIONS_KILL_SWITCH id=1 scope=paper"
    t0 = datetime(2026, 12, 4, 9, 35, tzinfo=_IST)
    for minutes in (0, 61, 120):
        await desk._record_cycle_outcome(
            "NSE:XIDX", None, [killed], t0 + timedelta(minutes=minutes)
        )
    assert repo.saved[-1][3]["refused_cycles"] == 0 and raised == []


def test_expiry_window_wait_only_when_every_refusal_is_out_of_band() -> None:
    from src.options.seller_desk import expiry_window_wait

    today = date(2026, 12, 4)
    other = (
        "seller_desk_no_trade_reason strategy=bull_put_spread reason=shared_risk_ceiling open=Rs1"
    )
    assert expiry_window_wait([_OOB, other], today) is None  # a real refusal is still a refusal
    assert expiry_window_wait([], today) is None
    weekend = _OOB.replace("dte=25", "dte=26")  # band opens Sat 12 Dec -> shown as Mon 14 Dec
    assert "opens ~14 Dec" in (expiry_window_wait([weekend], date(2026, 12, 4)) or "")
