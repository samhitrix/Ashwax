"""LLM swing agent must not be offered a stock it exited a few days ago (earlier: SYMBOL was
exited for +RsN on an earlier day and re-bought on an earlier day because the only guard is 'currently held' and
the day's top-20 relative-strength list contains the same leaders every day)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from src.strategies.llm_swing.pipeline import exclude_recent_exits


def test_recently_exited_symbols_are_removed_from_the_candidate_list() -> None:
    kept, dropped = exclude_recent_exits({"STOCKE", "XSTKAN", "MCX"}, {"STOCKE"})
    assert kept == {"XSTKAN", "MCX"} and dropped == ["STOCKE"]


def test_symbols_with_an_exchange_prefix_are_matched_too() -> None:
    kept, dropped = exclude_recent_exits({"XSTKAP", "MCX"}, {"NSE:XSTKAP"})
    assert kept == {"MCX"} and dropped == ["XSTKAP"]


def test_nothing_recent_changes_nothing() -> None:
    kept, dropped = exclude_recent_exits({"A", "B"}, set())
    assert kept == {"A", "B"} and dropped == []


_DB = os.environ.get("DB_URL")
if not _DB:
    try:
        from dotenv import dotenv_values

        _DB = dotenv_values(Path(__file__).parents[3] / ".env").get("DB_URL")
    except Exception:  # noqa: BLE001
        _DB = None


@pytest.mark.skipif(not _DB, reason="no DB_URL available")
def test_recently_exited_query_runs_against_both_trade_tables_and_normalises_symbols() -> None:
    import asyncio

    import asyncpg
    from src import orchestrator as orch

    async def go():
        pool = await asyncpg.create_pool(_DB, min_size=1, max_size=1)
        try:
            return await orch._recently_exited_symbols(pool, 3650)  # everything ever exited
        finally:
            await pool.close()

    s = asyncio.run(go())
    assert isinstance(s, set) and len(s) > 0
    assert all(not x.startswith("NSE:") for x in s)  # normalised to bare symbols


class _Pos:
    def __init__(self, symbol: str) -> None:
        self.symbol = symbol


class _OM:
    def __init__(self, *syms: str) -> None:
        self._p = [_Pos(s) for s in syms]

    def get_monitored(self) -> list[_Pos]:
        return self._p


def test_held_and_open_order_symbols_of_the_strategys_own_mode_come_off_the_menu() -> None:
    from src import orchestrator as orch

    shared = {
        "strategy_execution_mode": {"agent_x": "paper"},
        "held_symbols_paper": {"NSE:AAA"},
        "held_symbols_live": {"LIVEONLY"},  # live book must never block a paper idea
        "order_monitor": _OM("NSE:BBB"),
    }
    held = orch._swing_held_symbols(shared, "agent_x")
    assert held == {"AAA", "BBB"}
    kept, dropped = exclude_recent_exits({"AAA", "BBB", "CCC", "LIVEONLY"}, held)
    assert kept == {"CCC", "LIVEONLY"} and dropped == ["AAA", "BBB"]


def test_nothing_held_leaves_the_menu_alone() -> None:
    from src import orchestrator as orch

    shared = {"strategy_execution_mode": {"agent_x": "paper"}, "held_symbols_paper": set()}
    assert orch._swing_held_symbols(shared, "agent_x") == set()


@pytest.mark.parametrize(
    ("replied", "traded", "reasons", "want"),
    [
        (False, False, [], "llm_failed"),
        (True, True, ["executed", "already_held"], "traded"),
        (True, False, [], "no_trade_today"),
        (True, False, ["not_filled", "already_held"], "resting"),
        (True, False, ["already_held", "already_held"], "all_already_held"),
        (True, False, ["already_held", "crm_blocked:G9"], "all_blocked"),
    ],
)
def test_journal_verdict_says_what_actually_happened(replied, traded, reasons, want) -> None:
    from src.strategies.llm_swing.pipeline import swing_run_decision

    assert swing_run_decision(replied, traded, reasons) == want


def test_a_resting_entry_order_is_reported_as_resting_not_refused() -> None:
    import inspect

    from src import orchestrator as orch

    src = inspect.getsource(orch._llm_swing_scan_loop)
    assert '"resting" if reason == "not_filled"' in src


# --- breadth gate -------------------------------------------------------------
import numpy as _np  # noqa: E402
import pandas as _pd  # noqa: E402
from src.strategies.llm_swing.pipeline import (  # noqa: E402
    market_breadth_above_sma,
    swing_breadth_blocked,
)


def _panel(n_up: int, n_down: int, bars: int = 220) -> _pd.DataFrame:
    rising = _np.linspace(100, 150, bars)
    falling = _np.linspace(150, 100, bars)
    cols = {f"UPX{i}": rising for i in range(n_up)} | {f"DNX{i}": falling for i in range(n_down)}
    return _pd.DataFrame(cols)


def test_breadth_counts_share_above_200dma() -> None:
    assert market_breadth_above_sma(_panel(60, 40)) == pytest.approx(0.60)


def test_breadth_ignores_symbols_without_full_window() -> None:
    p = _panel(60, 60)
    p.iloc[:50, :60] = _np.nan  # rising names lack 200 closes -> excluded
    assert market_breadth_above_sma(p, min_symbols=50) == pytest.approx(0.0)


def test_breadth_unknown_when_too_few_symbols_or_bars() -> None:
    assert market_breadth_above_sma(_panel(30, 20)) is None
    assert market_breadth_above_sma(_panel(80, 40, bars=150)) is None
    assert market_breadth_above_sma(None) is None


@pytest.mark.parametrize(
    "min_pct,breadth,blocked",
    [
        (None, 0.10, False),
        (None, None, False),
        (50, 0.49, True),
        (50, 0.50, False),
        (50, 0.70, False),
        (50, None, True),
    ],
)
def test_breadth_gate(min_pct, breadth, blocked) -> None:  # type: ignore[no-untyped-def]
    assert swing_breadth_blocked(min_pct, breadth) is blocked
