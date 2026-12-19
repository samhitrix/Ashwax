"""OPTIONS KILL SWITCH (src/options/options_kill_switch.py): scope, selection, retries, entry block, resume."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from src.options import options_kill_switch as ks

DAY = date(2030, 1, 7)
NOW = datetime(2030, 1, 7, 11, 0)


class FakeRepo:
    def __init__(self, rows: list[dict[str, Any]], fail: bool = False) -> None:
        self.rows, self.fail, self.updates = rows, fail, []

    async def load_active_kill_switch(self, day: date) -> list[dict[str, Any]]:
        if self.fail:
            raise RuntimeError("db down")
        return [dict(r) for r in self.rows]

    async def update_kill_switch(self, rid: int, status: str, result: dict[str, Any]) -> None:
        self.updates.append((rid, status, result))


class FakeDesk:
    def __init__(
        self,
        positions: dict[str, bool],
        held: dict[str, bool] | None = None,
        fail: set[str] | None = None,
    ):
        self.positions = {k: SimpleNamespace(is_paper=v) for k, v in positions.items()}
        self.held_positions = {k: SimpleNamespace(is_paper=v) for k, v in (held or {}).items()}
        self.fail = fail or set()
        self.closed: list[tuple[str, str]] = []
        self._repo: Any = None

    def _pos_is_paper(self, pos: Any) -> bool:
        return pos.is_paper

    async def _close_position(self, pid: str, *, reason: str) -> None:
        if pid in self.fail:
            raise RuntimeError("broker refused")
        self.closed.append((pid, reason))
        self.positions.pop(pid, None)
        self.held_positions.pop(pid, None)


def _row(scope: str, ids: list[str], rid: int = 1, status: str = "PENDING") -> dict[str, Any]:
    return {
        "id": rid,
        "requested_at": NOW,
        "scope": scope,
        "position_ids": ids,
        "status": status,
        "result": {},
    }


@pytest.fixture(autouse=True)
def _clean() -> None:
    ks.reset()


def _run(desk: FakeDesk, repo: FakeRepo) -> list[tuple[bool, str]]:
    alerts: list[tuple[bool, str]] = []
    desk._repo = repo
    asyncio.run(ks.refresh(repo, DAY))
    asyncio.run(ks.process(desk, NOW, lambda p, m: alerts.append((p, m))))
    return alerts


def test_live_scope_never_closes_paper_and_unticked_untouched() -> None:
    desk = FakeDesk({"L1": False, "L2": False, "P1": True})
    repo = FakeRepo([_row("live", ["L1", "P1"])])  # P1 slipped in: out of scope
    _run(desk, repo)
    assert desk.closed == [("L1", ks.KILL_REASON)]
    assert "L2" in desk.positions and "P1" in desk.positions
    rid, status, result = repo.updates[-1]
    assert status == "DONE" and result["closed"] == ["L1"] and result["skipped"] == ["P1"]


def test_all_scope_closes_both_and_held_positions() -> None:
    desk = FakeDesk({"L1": False}, held={"P9": True})
    repo = FakeRepo([_row("all", ["L1", "P9"])])
    _run(desk, repo)
    assert {c[0] for c in desk.closed} == {"L1", "P9"}


def test_position_not_in_desk_is_skipped_not_closed() -> None:
    desk = FakeDesk({"L1": False})
    repo = FakeRepo([_row("live", ["GONE"])])
    _run(desk, repo)
    assert desk.closed == []
    assert repo.updates[-1][1] == "DONE" and repo.updates[-1][2]["skipped"] == ["GONE"]


def test_failed_close_is_retried_and_row_not_done() -> None:
    desk = FakeDesk({"L1": False}, fail={"L1"})
    repo = FakeRepo([_row("live", ["L1"])])
    alerts = _run(desk, repo)
    assert repo.updates[-1][1] == "RUNNING" and "L1" in repo.updates[-1][2]["failed"]
    assert sum("FAILED" in m for _, m in alerts) == 1
    # next tick: broker accepts -> closed, DONE, failure cleared, no second failure alert
    desk.fail.clear()
    repo.rows = [{**_row("live", ["L1"]), "status": "RUNNING", "result": repo.updates[-1][2]}]
    _run(desk, repo)
    assert repo.updates[-1][1] == "DONE" and repo.updates[-1][2]["failed"] == {}


def test_double_press_does_not_reclose() -> None:
    desk = FakeDesk({"L1": False})
    repo = FakeRepo([_row("live", ["L1"], rid=1), _row("live", ["L1"], rid=2)])
    _run(desk, repo)
    assert desk.closed == [("L1", ks.KILL_REASON)]


def test_entries_blocked_only_for_scoped_mode() -> None:
    asyncio.run(ks.refresh(FakeRepo([_row("paper", [])]), DAY))
    assert ks.entries_blocked(True, DAY) and ks.KILL_REASON in ks.entries_blocked(True, DAY)
    assert ks.entries_blocked(False, DAY) is None


def test_block_lifts_next_ist_day_and_on_resume() -> None:
    repo = FakeRepo([_row("all", [])])
    asyncio.run(ks.refresh(repo, DAY))
    assert ks.entries_blocked(False, date(2030, 1, 8)) is None  # 00:00 IST auto-resume
    repo.rows = []  # API set resumed_at -> row no longer active
    asyncio.run(ks.refresh(repo, DAY))
    assert ks.entries_blocked(False, DAY) is None


def test_read_error_fails_closed() -> None:
    asyncio.run(ks.refresh(FakeRepo([], fail=True), DAY))
    assert ks.entries_blocked(True, DAY) and ks.entries_blocked(False, DAY)


def test_repo_without_reader_never_blocks() -> None:
    asyncio.run(ks.refresh(object(), DAY))
    asyncio.run(ks.refresh(None, DAY))
    assert ks.entries_blocked(True, DAY) is None and ks.entries_blocked(False, DAY) is None


def test_validate_request() -> None:
    open_rows = {"L1": False, "P1": True}
    assert ks.validate_request("live", ["L1", "L1"], "EXIT", open_rows) == ("live", ["L1"])
    assert ks.validate_request("all", [], "EXIT", open_rows) == ("all", [])
    with pytest.raises(ValueError, match="EXIT"):
        ks.validate_request("live", ["L1"], "exit", open_rows)
    with pytest.raises(ValueError, match="scope"):
        ks.validate_request("both", [], "EXIT", open_rows)
    with pytest.raises(ValueError, match="X9"):
        ks.validate_request("all", ["X9"], "EXIT", open_rows)


def test_scope_comes_from_ticked_positions_not_the_tab() -> None:
    # earlier: one live position closed from the All tab paused paper too.
    open_rows = {"L1": False, "P1": True}
    assert ks.validate_request("all", ["L1"], "EXIT", open_rows) == ("live", ["L1"])
    assert ks.validate_request("live", ["P1"], "EXIT", open_rows) == ("paper", ["P1"])
    assert ks.validate_request("live", ["L1", "P1"], "EXIT", open_rows)[0] == "all"
    assert ks.validate_request(None, ["L1"], "EXIT", open_rows)[0] == "live"


def _r(rid: int, scope: str, status: str = "DONE") -> dict[str, Any]:
    return {"id": rid, "scope": scope, "status": status}


def test_resume_live_keeps_paper_paused() -> None:
    rows = [_r(1, "all"), _r(2, "live"), _r(3, "paper")]
    assert ks.resume_plan(rows, "live") == ([2], {1: "paper"}, [])
    assert ks.resume_plan(rows, "paper") == ([3], {1: "live"}, [])


def test_resume_all_lifts_everything() -> None:
    assert ks.resume_plan([_r(1, "all"), _r(2, "live"), _r(3, "paper")], "all") == (
        [1, 2, 3],
        {},
        [],
    )


def test_resume_stops_a_close_that_is_still_running() -> None:
    # earlier: the feed was dead, the close never finished, and Resume stayed disabled all day.
    rows = [_r(1, "live", "RUNNING"), _r(2, "paper", "RUNNING")]
    assert ks.resume_plan(rows, "live") == ([1], {}, [1])  # paper's running close untouched
    assert ks.resume_plan([_r(1, "all", "RUNNING")], "paper") == ([], {1: "live"}, [1])
    with pytest.raises(ValueError, match="mode"):
        ks.resume_plan(rows, "both")


# ── optional pause (operator decision) ─────────────────────────────────────


def test_close_only_press_needs_a_ticked_position() -> None:
    open_rows = {"L1": False}
    assert ks.validate_request("live", ["L1"], "EXIT", open_rows, pause=False) == ("live", ["L1"])
    with pytest.raises(ValueError, match="nothing to do"):
        ks.validate_request("live", [], "EXIT", open_rows, pause=False)


def test_close_only_press_blocks_no_entries_and_has_nothing_to_resume() -> None:
    from datetime import date

    day = date(2026, 12, 15)
    ks.reset()
    ks._CACHE.update(
        day=day,
        rows=[{"id": 7, "scope": "live", "status": "RUNNING", "pause_entries": False}],
        failed_day=None,
    )
    assert ks.entries_blocked(False, day) is None
    assert ks.resume_plan(ks._CACHE["rows"], "live") == ([], {}, [])
    ks._CACHE["rows"][0]["pause_entries"] = True
    assert ks.entries_blocked(False, day) is not None
    ks.reset()


def test_press_after_the_close_belongs_to_the_next_trading_day() -> None:
    # earlier: a 19:52 press was stored for today and silently dropped at midnight.
    from datetime import date, datetime
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    assert ks.press_day(datetime(2026, 10, 13, 9, 0, tzinfo=ist)) == date(2026, 10, 13)  # pre-open
    assert ks.press_day(datetime(2026, 10, 13, 12, 0, tzinfo=ist)) == date(2026, 10, 13)
    assert ks.press_day(datetime(2026, 10, 13, 19, 52, tzinfo=ist)) == date(2026, 10, 14)
    assert ks.press_day(datetime(2026, 10, 16, 19, 0, tzinfo=ist)) == date(2026, 10, 19)  # Fri→Mon
    assert ks.press_day(datetime(2026, 10, 17, 11, 0, tzinfo=ist)) == date(2026, 10, 19)  # Saturday
