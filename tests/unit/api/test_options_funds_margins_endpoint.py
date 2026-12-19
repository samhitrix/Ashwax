"""Dashboard API: /api/options_funds_margins -- Funds & Margins strip, paper
and live, recomputed independently of the orchestrator's in-process state
(API and orchestrator are separate processes)."""

from __future__ import annotations

from typing import Any

import pytest
from src.api import server


class _FakePool:
    def __init__(self, total_committed: float) -> None:
        self._total = total_committed

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any]:
        return {"total": self._total}


class _FakeKite:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def margins(self) -> dict[str, Any]:
        return self._payload


_KITE_MARGINS = {
    "equity": {
        "net": 950_000.0,
        "available": {"cash": 0.0, "live_balance": 210_558.0, "collateral": 739_442.0},
        "utilised": {"debits": 185_000.0},
    }
}


@pytest.mark.asyncio
async def test_paper_side_derives_from_options_capital_and_open_margin(monkeypatch):
    monkeypatch.setattr(server, "_db_pool", _FakePool(24_206.0))
    from src.options import seller_settings as _ss

    monkeypatch.setattr(_ss, "load_settings", lambda: {"options_capital_rupees": 1_000_000.0})
    monkeypatch.setattr(server, "_kite", lambda: _FakeKite(_KITE_MARGINS))

    out = await server.get_options_funds_margins()

    assert out["paper"]["fundAvailable"] == 1_000_000.0
    assert out["paper"]["marginAvailable"] == 1_000_000.0 - 24_206.0
    assert out["paper"]["sharedRiskCeiling"] > 0


@pytest.mark.asyncio
async def test_live_side_reads_from_broker_margins(monkeypatch):
    monkeypatch.setattr(server, "_db_pool", _FakePool(0.0))
    from src.options import seller_settings as _ss

    monkeypatch.setattr(_ss, "load_settings", lambda: {"options_capital_rupees": 1_000_000.0})
    monkeypatch.setattr(server, "_kite", lambda: _FakeKite(_KITE_MARGINS))

    out = await server.get_options_funds_margins()

    assert out["live"]["fundAvailable"] == 210_558.0  # free cash (live_balance fallback)
    assert out["live"]["marginAvailable"] == 950_000.0  # total margin capacity (equity.net)
    # each account against its own capital: 3% of live account value (net + margin in use)
    assert out["live"]["sharedRiskCeiling"] == pytest.approx(1_135_000.0 * 0.03)
    assert out["paper"]["sharedRiskCeiling"] == pytest.approx(1_000_000.0 * 0.03)


@pytest.mark.asyncio
async def test_broker_failure_leaves_live_figures_at_zero_not_crashing(monkeypatch):
    monkeypatch.setattr(server, "_db_pool", _FakePool(0.0))
    from src.options import seller_settings as _ss

    monkeypatch.setattr(_ss, "load_settings", lambda: {"options_capital_rupees": 1_000_000.0})

    def _raise(*a: Any, **k: Any) -> Any:
        raise RuntimeError("kite down")

    monkeypatch.setattr(server, "_kite", _raise)

    out = await server.get_options_funds_margins()

    assert out["live"]["fundAvailable"] == 0.0
    assert out["live"]["marginAvailable"] == 0.0
    assert out["paper"]["sharedRiskCeiling"] > 0
    assert out["live"]["sharedRiskCeiling"] == 0.0  # account unknown: no invented ceiling


@pytest.mark.asyncio
async def test_no_pool_leaves_paper_margin_committed_at_zero(monkeypatch):
    monkeypatch.setattr(server, "_db_pool", None)
    from src.options import seller_settings as _ss

    monkeypatch.setattr(_ss, "load_settings", lambda: {"options_capital_rupees": 1_000_000.0})
    monkeypatch.setattr(server, "_kite", lambda: _FakeKite(_KITE_MARGINS))

    out = await server.get_options_funds_margins()

    assert out["paper"]["marginAvailable"] == 1_000_000.0


@pytest.mark.asyncio
async def test_shared_risk_used_is_worst_case_loss_per_account_not_margin(monkeypatch):
    class _Pool(_FakePool):
        async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
            row = {"is_paper": True, "entry_margin": 90_000.0}
            return [
                {**row, "strategy_type": "bear_call_spread", "max_loss": 9_000.0},
                {**row, "strategy_type": "bull_put_spread", "max_loss": 7_000.0},
                {**row, "strategy_type": "nifty_weekly_iron_condor", "max_loss": 70_000.0},
                {**row, "strategy_type": "iron_condor", "max_loss": 5_000.0, "is_paper": False},
            ]

    monkeypatch.setattr(server, "_db_pool", _Pool(270_000.0))
    from src.options import seller_settings as _ss

    monkeypatch.setattr(_ss, "load_settings", lambda: {"options_capital_rupees": 1_000_000.0})
    monkeypatch.setattr(server, "_kite", lambda: _FakeKite(_KITE_MARGINS))

    out = await server.get_options_funds_margins()

    assert out["paper"]["sharedRiskUsed"] == 16_000.0  # own-slot condor not counted
    assert out["live"]["sharedRiskUsed"] == 5_000.0


class _RiskPool(_FakePool):
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__(0.0)
        self._rows = rows

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        return self._rows


@pytest.mark.asyncio
async def test_total_risk_includes_positions_outside_the_shared_limit(monkeypatch):
    def row(strategy: str, loss: float) -> dict[str, Any]:
        return {"is_paper": True, "strategy_type": strategy, "max_loss": loss, "entry_margin": 1.0}

    rows = [row("bear_call_spread", 9_000.0), row("nifty_weekly_iron_condor", 70_000.0)]
    monkeypatch.setattr(server, "_db_pool", _RiskPool(rows))
    monkeypatch.setattr(server, "_kite", lambda: _FakeKite(_KITE_MARGINS))

    out = await server.get_options_funds_margins()

    assert out["paper"]["sharedRiskUsed"] == 9_000.0
    assert out["paper"]["totalRiskUsed"] == 79_000.0
    assert out["live"]["totalRiskUsed"] == 0.0
