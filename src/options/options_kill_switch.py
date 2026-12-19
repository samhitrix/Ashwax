"""OPTIONS KILL SWITCH -- operator-pressed close of the agent's options positions + entry block.

The dashboard (API process) inserts one row per press into DB table ``options_kill_switch`` (migration 098):
scope ("paper" / "live" / "all"), the position ids the operator left ticked, and the IST day. This module runs
inside the orchestrator's options loop (src/options/short_premium.tick, every ~10 s):

    refresh()          read today's not-resumed rows into a cache (seller desk loop refreshes too)
    entries_blocked()  why NEW options entries of a mode are refused -- SellerDesk.entries_blocked_reason calls
                       it first, so every options entry path (intraday engine + seller desk) is covered
    process()          close every selected, in-scope position still held by the desk through
                       SellerDesk._close_position (broker truth first, shorts before longs, never re-sends a leg)

Only positions the desk holds are touched = only agent-opened positions; a position the operator unticked, one
outside the row's scope, or anything not in the desk is never closed. A failed close stays pending and is retried
every tick until the position is closed or gone. The block lasts until the operator resumes that mode (API sets
resumed_at, or narrows an "all" row to the mode still paused) or the IST day changes -- the midnight auto-resume
is the day comparison itself. The scope of a press with positions ticked is derived from them (validate_request).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from src.market import sessions as _sessions

_LOG = logging.getLogger("options.kill_switch")
_IST = ZoneInfo("Asia/Kolkata")
KILL_REASON = "OPTIONS_KILL_SWITCH"
SCOPES = ("paper", "live", "all")

# Today's active rows. "failed_day": a refresh attempt failed today and none has succeeded since -- entries are
# then refused (fail closed: an unreadable kill switch must never let new risk in).
_CACHE: dict[str, Any] = {"day": None, "rows": [], "failed_day": None}
_alerted_failures: set[tuple[int, str]] = set()

Alert = Callable[[bool, str], None]


def press_day(now: datetime) -> date:
    """The IST trading day a press made at ``now`` belongs to: today until the F&O close, else the
    next trading day. Found live earlier a press at 19:52 was stored for today, closes wait for
    the session, and at 00:00 the engine only reads the new day's presses -- so it was silently
    dropped and never closed anything. Its pause (if ticked) applies to that same day."""
    from datetime import timedelta

    from src.market.calendar import is_trading_day

    d = now.date()
    after_close = now.hour * 60 + now.minute > _sessions.minutes(_sessions.regular_close("nse_fo"))
    if is_trading_day(d) and not after_close:
        return d
    d += timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


def _pauses(row: dict[str, Any]) -> bool:
    """Whether a press pauses new entries (migration 102; rows read before it always paused)."""
    return row.get("pause_entries", True) is not False


def covers(scope: str, is_paper: bool) -> bool:
    """True when a row of ``scope`` applies to a position / entry of mode ``is_paper``."""
    return scope == "all" or (scope == "paper") == is_paper


def scope_of(is_paper_flags: list[bool]) -> str:
    """The pause scope for a set of positions being closed: paper only, live only, or both ("all")."""
    modes = set(is_paper_flags)
    if modes == {True}:
        return "paper"
    if modes == {False}:
        return "live"
    return "all"


def validate_request(
    scope: Any,
    position_ids: Any,
    confirm: Any,
    open_is_paper: dict[str, bool],
    pause: bool = True,
) -> tuple[str, list[str]]:
    """Check a dashboard press. ``open_is_paper`` = every OPEN options_positions row (id -> is_paper).

    Returns (scope, ids) or raises ValueError. With positions ticked, the scope comes from them (operator
    rule earlier: closing live pauses live only, paper pauses paper only, both pauses both) and the
    request's scope is ignored. With nothing ticked the press only pauses entries, of the request's scope.
    """
    if confirm != "EXIT":
        raise ValueError('confirmation text must be exactly "EXIT"')
    if not isinstance(position_ids, list) or not all(isinstance(p, str) for p in position_ids):
        raise ValueError("positionIds must be a list of position ids")
    ids = list(dict.fromkeys(position_ids))
    bad = [p for p in ids if p not in open_is_paper]
    if bad:
        raise ValueError(f"not open: {', '.join(bad)}")
    if ids:
        return scope_of([open_is_paper[p] for p in ids]), ids
    if not pause:
        raise ValueError("nothing ticked and Pause off: nothing to do")
    if scope not in SCOPES:
        raise ValueError(f"nothing ticked: scope must be one of {', '.join(SCOPES)}")
    return scope, ids


def resume_plan(
    rows: list[dict[str, Any]], mode: str
) -> tuple[list[int], dict[int, str], list[int]]:
    """Lift the entry pause of ``mode`` ("live" / "paper" / "all") from today's active rows.

    Returns (rows to mark resumed, {row id: scope that stays paused}, rows of that mode still closing).
    A row covering both modes resumed for one keeps the other paused. A row still closing is resumed too:
    Resume stops its remaining closes of that mode (a resumed row leaves the cache; a narrowed one skips the
    lifted mode's positions as out of scope) -- the third list names them so the caller can say so. Found
    live earlier: with the price feed dead a close could never finish, and refusing Resume until it did
    left the operator's Resume button disabled all session.
    """
    if mode not in SCOPES:
        raise ValueError(f"mode must be one of {', '.join(SCOPES)}")
    lifted = {"paper", "live"} if mode == "all" else {mode}
    resume: list[int] = []
    narrow: dict[int, str] = {}
    busy: list[int] = []
    for row in rows:
        if not _pauses(row):  # a close-only press has nothing to resume
            continue
        scope = str(row["scope"])
        held = {"paper", "live"} if scope == "all" else {scope}
        if not held & lifted:
            continue
        if row.get("status") != "DONE":
            busy.append(int(row["id"]))
        left = held - lifted
        if left:
            narrow[int(row["id"])] = left.pop()
        else:
            resume.append(int(row["id"]))
    return resume, narrow, busy


def reset() -> None:
    """Clear module state (tests)."""
    _CACHE.update(day=None, rows=[], failed_day=None)
    _alerted_failures.clear()


async def refresh(repo: Any, day: date) -> None:
    """Read today's active rows. A failed read keeps the last cache and marks the day failed (fail closed)."""
    loader = getattr(repo, "load_active_kill_switch", None)
    if loader is None:  # no DB repo (or one without the table's reader): no press can exist
        return
    try:
        rows = await loader(day)
    except Exception as exc:  # noqa: BLE001 -- never break the options loop
        _CACHE["failed_day"] = day
        _LOG.warning(
            "options_kill_switch_read_failed day=%s err=%s -- options entries refused", day, exc
        )
        return
    _CACHE.update(day=day, rows=rows, failed_day=None)


def entries_blocked(is_paper: bool, day: date) -> str | None:
    """Why new options entries of this mode are refused today, or None."""
    if _CACHE["failed_day"] == day:
        return f"{KILL_REASON} state unreadable"
    if _CACHE["day"] != day:
        return None  # rows of an earlier day never block: auto-resume at 00:00 IST
    for row in _CACHE["rows"]:
        if _pauses(row) and covers(str(row["scope"]), is_paper):
            at = row.get("requested_at")
            since = (
                f" since {at.astimezone(_IST) if at.tzinfo else at:%H:%M} IST"
                if isinstance(at, datetime)
                else ""
            )
            return f"{KILL_REASON} id={row['id']} scope={row['scope']}{since}"
    return None


async def process(desk: Any, now: datetime, alert: Alert) -> None:
    """Close the selected positions of every unfinished row of today. Never raises."""
    day = now.date()
    if _CACHE["day"] != day:
        return
    if not _sessions.is_regular_session(now, "nse_fo"):
        return  # entries stay blocked; closes wait for the market, never a stale or AMO fill
    repo = getattr(desk, "_repo", None)
    for row in _CACHE["rows"]:
        if row["status"] == "DONE":
            continue
        try:
            await _process_row(desk, row, repo, alert)
        except Exception as exc:  # noqa: BLE001 -- one bad row must not stop the others / the engine
            _LOG.error("options_kill_switch_row_failed id=%s err=%s", row.get("id"), exc)


async def _process_row(desk: Any, row: dict[str, Any], repo: Any, alert: Alert) -> None:
    rid, scope = int(row["id"]), str(row["scope"])
    res = dict(row.get("result") or {})
    closed: list[str] = list(res.get("closed") or [])
    skipped: list[str] = list(res.get("skipped") or [])
    failed: dict[str, str] = dict(res.get("failed") or {})
    selected = [str(p) for p in row.get("position_ids") or []]
    alert_paper = scope == "paper"  # "all" alerts on the live channel: real money is involved
    if row["status"] == "PENDING":
        _LOG.warning(
            "options_kill_switch_started id=%s scope=%s selected=%d", rid, scope, len(selected)
        )
        alert(
            alert_paper,
            f"OPTIONS KILL SWITCH pressed (scope {scope.upper()}): closing {len(selected)} position(s); "
            + (
                "new options entries blocked until Resume or 00:00 IST"
                if _pauses(row)
                else "no pause: strategies keep trading"
            ),
        )
    pending: list[str] = []
    for pid in selected:
        if pid in closed or pid in skipped:
            continue
        pos = desk.positions.get(pid) or desk.held_positions.get(pid)
        if pos is None:  # already closed by its own exit, or never held by this desk
            skipped.append(pid)
            failed.pop(pid, None)
            continue
        if not covers(scope, desk._pos_is_paper(pos)):
            _LOG.warning("options_kill_switch_out_of_scope id=%s pos=%s scope=%s", rid, pid, scope)
            skipped.append(pid)
            continue
        try:
            await desk._close_position(pid, reason=KILL_REASON)
        except Exception as exc:  # noqa: BLE001 -- retried next tick
            err = str(exc)[:200]
        else:
            err = (
                "still open after close (no executor / not confirmed) -- retried"
                if pid in desk.positions or pid in desk.held_positions
                else ""
            )
        if not err:
            closed.append(pid)
            failed.pop(pid, None)
            continue
        failed[pid] = err
        pending.append(pid)
        _LOG.error("options_kill_switch_close_failed id=%s pos=%s err=%s", rid, pid, err)
        if (rid, pid) not in _alerted_failures:
            _alerted_failures.add((rid, pid))
            alert(
                alert_paper,
                f"OPTIONS KILL SWITCH: close of {pid} FAILED, retrying every tick: {err}",
            )
    status = "RUNNING" if pending else "DONE"
    result = {"closed": closed, "skipped": skipped, "failed": failed}
    row["status"], row["result"] = status, result
    if repo is not None:
        try:
            await repo.update_kill_switch(rid, status, result)
        except Exception as exc:  # noqa: BLE001 -- progress is re-derived next tick from the desk
            _LOG.warning("options_kill_switch_persist_failed id=%s err=%s", rid, exc)
    if status == "DONE":
        _LOG.warning(
            "options_kill_switch_done id=%s scope=%s closed=%d skipped=%d",
            rid, scope, len(closed), len(skipped),
        )  # fmt: skip
        alert(
            alert_paper,
            f"OPTIONS KILL SWITCH done (scope {scope.upper()}): closed {len(closed)}, already flat {len(skipped)}. "
            + (
                "Entries stay blocked until Resume or 00:00 IST."
                if _pauses(row)
                else "No pause: strategies keep trading."
            ),
        )
