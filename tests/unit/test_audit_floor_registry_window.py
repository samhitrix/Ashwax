"""Capital-floor halt, unreadable registry, F&O order window."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from src.brokers.adapters.kite import adapter as kite_adapter
from src.risk import crm as crm_mod
from src.strategies.registry import StrategyRegistry

from tests.unit.risk.test_crm import _ctx, _sig

_IST = ZoneInfo("Asia/Kolkata")


def test_supervisor_halt_blocks_every_new_entry() -> None:
    crm_mod.set_system_halt(lambda: "capital floor breached")
    try:
        decision = crm_mod.CentralRiskManager().evaluate(_sig(), _ctx())
    finally:
        crm_mod.set_system_halt(None)
    first = decision.gate_results[0]
    assert (first.gate_id, first.decision) == ("G0", crm_mod.GateDecision.BLOCK)
    assert "floor" in first.reason


def test_unreadable_registry_keeps_the_last_disabled_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    reg_file = tmp_path / "config" / "strategies_registry.json"
    reg_file.write_text('{"strategies": [{"name": "off_one", "enabled": false}]}')
    specs = tmp_path / "specs"
    specs.mkdir()
    (specs / "off_one.json").write_text('{"meta": {"name": "off_one"}}')
    loaded: list[str] = []
    registry = StrategyRegistry(strategy_dirs=[specs])
    monkeypatch.setattr(registry, "register", lambda data, **kw: loaded.append("x"))
    registry.reload()
    reg_file.write_text("{,")
    registry.reload()
    assert loaded == []


def test_registry_unreadable_from_the_start_loads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "strategies_registry.json").write_text("{,")
    specs = tmp_path / "specs"
    specs.mkdir()
    (specs / "a.json").write_text('{"meta": {"name": "a"}}')
    loaded: list[str] = []
    registry = StrategyRegistry(strategy_dirs=[specs])
    monkeypatch.setattr(registry, "register", lambda data, **kw: loaded.append("x"))
    registry.reload()
    assert loaded == []


@pytest.mark.parametrize(("exchange", "ok"), [("NFO", True), ("BFO", True), ("NSE", False)])
def test_fno_orders_are_accepted_until_the_fno_close(
    exchange: str, ok: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def, override]
            return datetime(2026, 12, 14, 15, 35, tzinfo=_IST)

    monkeypatch.setattr(kite_adapter, "datetime", _Clock)
    variety = kite_adapter.KiteAdapter._current_order_variety
    if ok:
        assert variety(exchange=exchange) == "regular"  # type: ignore[arg-type]
    else:
        with pytest.raises(kite_adapter.OrderWindowClosed):
            variety(exchange=exchange)  # type: ignore[arg-type]
