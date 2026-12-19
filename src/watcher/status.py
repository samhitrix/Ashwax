"""What the dashboard may say about a check.

One list of every status the status API can return. Only ``OK`` is healthy, and the API gives
it only for a fresh run of an enabled check while the watcher is switched on and alive.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from src.watcher.segments import (
    CHECK_SEGMENTS,
    MARKET_HOURS_ONLY,
    SEGMENTS,
    as_dict,
    segments_of_finding,
)
from src.watcher.settings import FIX_ACTIONS, MODE_KEY, parse_mode, parse_switch, switch_key

STATUSES: tuple[str, ...] = (
    "OK",  # the check ran lately, looked, and found nothing
    "FINDING",  # the check ran lately and found something
    "UNKNOWN",  # the check could not run (error or timeout)
    "NOT_JUDGED",  # the check ran but did not look (market closed, engine down, ...)
    "STALE",  # the last run is too old, or the watcher is not alive
    "NO_RUN",  # the check has never run
    "NOT_WATCHED",  # the check or the whole watcher is switched off
)
HEALTHY = "OK"
STALE_AFTER_INTERVALS = 3  # a run older than this many of the check's intervals is STALE


def display_status(
    stored: str | None,
    run_age_s: float | None,
    interval_s: float,
    *,
    watcher_enabled: bool,
    check_enabled: bool,
    alive: bool,
) -> str:
    """The status to show for one check. ``stored`` is the status of its last stored run."""
    if not watcher_enabled or not check_enabled:
        return "NOT_WATCHED"
    if not alive:
        return "STALE"
    if stored is None or run_age_s is None:
        return "NO_RUN"
    if run_age_s > STALE_AFTER_INTERVALS * interval_s:
        return "STALE"
    return stored if stored in STATUSES[:4] else "UNKNOWN"


def fix_summary(master: bool, state: Mapping[str, Any]) -> dict[str, Any]:
    """``mode`` and ``fix`` of the status API, from config ``fix.enabled`` and watcher_state rows.
    With ``fix.enabled`` off the mode is ``alert`` whatever is stored."""
    return {
        "mode": parse_mode(state.get(MODE_KEY)) if master is True else "alert",
        "fix": {
            "master": master,
            "actions": [
                {
                    "key": a.key,
                    "label": a.label,
                    "hint": a.hint,
                    "on": parse_switch(state.get(switch_key(a.key))),
                    "checkIds": list(a.check_ids),
                }
                for a in FIX_ACTIONS.values()
            ],
        },
    }


# Worst first. FINDING is not here: whether it holds a tile off OK depends on its incidents.
_NOT_GREEN_ORDER = ("UNKNOWN", "STALE", "NO_RUN", "NOT_WATCHED", "NOT_JUDGED")


def segment_summary(
    check_statuses: Mapping[str, str],
    open_incidents: Iterable[Mapping[str, Any]],
    registered: Iterable[str],
    *,
    muted_incidents: Iterable[Mapping[str, Any]] = (),
    check_findings: Mapping[str, int | None] | None = None,
) -> dict[str, dict[str, Any]]:
    """The dashboard tiles: ``{segment: {"status", "open", "checks"}}`` for every segment.

    An open incident always shows, even when the watcher is down: ``ACTION`` for an open P1,
    otherwise ``FINDING``. With nothing open the tile is ``OK`` only when every check of the
    segment ran fresh, else the worst of the checks' own non-green statuses from ``STATUSES``.
    A check in ``MARKET_HOURS_ONLY`` that reports NOT_JUDGED is outside its hours: it is left out of
    that decision and counted in the tile's ``waiting`` (shown only when above 0). A tile whose
    checks are all waiting stays NOT_JUDGED.
    A check whose run says FINDING is clean only if its open plus actively muted incidents (in
    any segment) number at least the run's findings; otherwise (incident not stored, or resolved
    by hand while the fault is still there) its segments are ``FINDING``. ``NOT_BUILT`` means no registered check covers the segment.

    Args:
        check_statuses: ``display_status`` of each registered check, by check id.
        open_incidents: Open, un-muted watcher incidents (invariant_id, severity, evidence).
        registered: Ids of the registered checks.
        muted_incidents: NOT_A_BUG watcher incidents whose mute has not expired (invariant_id).
        check_findings: Findings count of each check's last run, by check id, where known.
    """
    ids = [c for c in registered if c in CHECK_SEGMENTS]
    open_n = dict.fromkeys(SEGMENTS, 0)
    p1 = dict.fromkeys(SEGMENTS, False)
    open_incidents = list(open_incidents)
    accounted = Counter(i["invariant_id"] for i in (*open_incidents, *muted_incidents))
    counts = check_findings or {}
    unaccounted = {
        c
        for c in ids
        if check_statuses.get(c) == "FINDING" and accounted[c] < max(counts.get(c) or 0, 1)
    }
    for inc in open_incidents:
        for seg in segments_of_finding(inc["invariant_id"], as_dict(inc.get("evidence"))):
            open_n[seg] += 1
            p1[seg] = p1[seg] or inc["severity"] == "P1"
    out: dict[str, dict[str, Any]] = {}
    for seg in SEGMENTS:
        mine = [c for c in ids if seg in CHECK_SEGMENTS[c]]
        waiting: list[str] = []
        if not mine and not open_n[seg]:
            status = "NOT_BUILT"
        elif p1[seg]:
            status = "ACTION"
        elif open_n[seg] or unaccounted.intersection(mine):
            status = "FINDING"
        else:
            waiting = [
                c for c in mine if c in MARKET_HOURS_ONLY and check_statuses.get(c) == "NOT_JUDGED"
            ]
            seen = {check_statuses.get(c, "NO_RUN") for c in mine if c not in waiting}
            if not seen:
                seen = {"NOT_JUDGED"}
            worst = [s for s in _NOT_GREEN_ORDER if s in seen]
            clean = "OK" if seen <= {"OK", "FINDING"} else "UNKNOWN"
            status = worst[0] if worst else clean
        out[seg] = {"status": status, "open": open_n[seg], "checks": len(mine)}
        if status not in ("NOT_BUILT", "ACTION", "FINDING") and waiting:
            out[seg]["waiting"] = len(waiting)
    return out
