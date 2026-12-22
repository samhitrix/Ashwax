"""Vol-fade book stop, RECORD MODE ONLY (the design notes).

Every pass of the vol-fade loop, marks today's placed shorts as one book and journals the first time the
book's combined loss crosses each configured threshold, with the bid-ask spread of every still-open name
(the real cost of covering). At the end of the day it journals what a stop at each crossed level would
have done versus the actual result. It NEVER sends an order and never touches a position: the point is to
measure the real cover cost and the benefit over ~20 days before deciding anything (Y7 hinged on that cost).

Config: config/global.json llm_trader_vol_fade.book_stop = {"mode": "off"|"record", "thresholds_pct": [...]}.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from . import vol_fade_runner as vfr

_log = logging.getLogger(__name__)

JOURNAL = (
    Path(__file__).resolve().parents[3]
    / "data"
    / "research"
    / "llm_trader_vol_fade_book_stop.jsonl"
)
FIRST_MARK = "11:35"  # the tested entry clock; nothing is marked before it
LAST_MARK = "15:10"  # MIS square-off; the day summary is written after it


def book_mark_pct(legs: list[dict[str, Any]]) -> float:
    """Mean short return % of the book. Each leg: fill, and px (exit price if closed, else last price)."""
    rets = [(1.0 - float(leg["px"]) / float(leg["fill"])) * 100.0 for leg in legs]
    return sum(rets) / len(rets)


def new_crossings(mark: float, thresholds: list[float], seen: set[float]) -> list[float]:
    """Thresholds the book loss has newly reached (mark <= -threshold), smallest first."""
    return sorted(t for t in thresholds if mark <= -t and t not in seen)


def stop_benefit_pct(mark_at_cross: float, final_mark: float) -> float:
    """Percentage points the book stop would have added: stop result minus the actual result."""
    return mark_at_cross - final_mark


def _today_legs(day: str, journal: Path) -> list[dict[str, Any]]:
    """Placed picks of `day` from the vol-fade journal: symbol, tid, fill."""
    if not journal.exists():
        return []
    with journal.open(encoding="utf-8") as fh:
        for ln in fh:
            if not ln.strip():
                continue
            rec = json.loads(ln)
            if rec.get("day") == day:
                return [
                    {"sym": p["symbol"], "tid": p["tid"], "fill": float(p["fill"])}
                    for p in rec.get("picks", [])
                    if p.get("result") == "placed"
                ]
    return []


def _journal_state(day: str, path: Path) -> tuple[set[float], bool]:
    """(thresholds already journalled today, whether today's summary is written) -- restart safe."""
    seen: set[float] = set()
    done = False
    if path.exists():
        with path.open(encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                rec = json.loads(ln)
                if rec.get("day") != day:
                    continue
                if rec.get("event") == "cross":
                    seen.add(float(rec["threshold_pct"]))
                elif rec.get("event") == "day_summary":
                    done = True
    return seen, done


def _append(path: Path, rec: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, default=str) + "\n")


async def record_tick(
    shared: dict[str, Any],
    now: datetime,
    cfg: dict[str, Any],
    vf_journal: Path = vfr.JOURNAL,
    journal: Path = JOURNAL,
) -> None:
    """One pass: mark the book, journal new crossings, and the day summary after the square-off."""
    bs = cfg.get("book_stop") or {}
    if bs.get("mode", "off") != "record":
        return
    hhmm = now.strftime("%H:%M")
    if hhmm < FIRST_MARK:
        return
    day = now.date().isoformat()
    st = shared.setdefault("_vf_book_stop", {})
    if st.get("day") != day:
        seen, done = _journal_state(day, journal)
        st.clear()
        st.update(
            day=day,
            seen=seen,
            done=done,
            legs=_today_legs(day, vf_journal),
            exit={},
            worst=0.0,
            cross={},
        )
    if st["done"] or not st["legs"]:
        return
    repo, broker = shared.get("trade_repo"), shared.get("broker")
    if repo is None or broker is None:
        return
    thresholds = [float(t) for t in bs.get("thresholds_pct", [1.0, 1.5, 2.0, 3.0])]
    open_syms: list[str] = []
    legs: list[dict[str, Any]] = []
    for leg in st["legs"]:
        if leg["tid"] not in st["exit"]:
            row = await repo.get_by_agent_id(leg["tid"], is_paper=True)
            if row is not None and row["exit_price"] is not None and row["order_state"] == "CLOSED":
                st["exit"][leg["tid"]] = float(row["exit_price"])
        if leg["tid"] in st["exit"]:
            legs.append({**leg, "px": st["exit"][leg["tid"]], "closed": True})
        else:
            open_syms.append(leg["sym"])
            legs.append({**leg, "closed": False})
    if open_syms:
        ltp = await broker.get_ltp(open_syms)
        for leg in legs:
            if not leg["closed"]:
                leg["px"] = float(ltp.get(leg["sym"]) or leg["fill"])
    mark = book_mark_pct(legs)
    st["worst"] = min(st["worst"], mark)
    for t in new_crossings(mark, thresholds, st["seen"]):
        st["seen"].add(t)
        spreads = {s: (await vfr._spread(shared, s))["spread_pct"] for s in open_syms}
        st["cross"][t] = mark
        _append(
            journal,
            {
                "event": "cross",
                "day": day,
                "ts": now.isoformat(),
                "threshold_pct": t,
                "book_mark_pct": round(mark, 3),
                "legs": [
                    {"sym": g["sym"], "fill": g["fill"], "px": g["px"], "closed": g["closed"]}
                    for g in legs
                ],
                "open_spread_pct": spreads,
            },
        )
        _log.warning(
            "vol_fade_book_stop_RECORD day=%s threshold=%.1f mark=%.2f (no order sent)",
            day,
            t,
            mark,
        )
    if hhmm >= LAST_MARK and not open_syms:
        _append(
            journal,
            {
                "event": "day_summary",
                "day": day,
                "ts": now.isoformat(),
                "final_mark_pct": round(mark, 3),
                "worst_mark_pct": round(st["worst"], 3),
                "stop_benefit_pct": {
                    str(t): round(stop_benefit_pct(m, mark), 3)
                    for t, m in sorted(st["cross"].items())
                },
            },
        )
        st["done"] = True
