"""Helpers shared by the watcher check modules (IST time handling, JSON-safe evidence, the two
trade tables)."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from src.watcher.types import CheckContext, Mode

IST = ZoneInfo("Asia/Kolkata")
TABLES: tuple[tuple[str, Mode], ...] = (("paper_trades", "paper"), ("trades", "live"))
Rows = dict[str, list[dict[str, Any]]]


def _ist(ts: datetime) -> datetime:
    return ts.astimezone(IST)


def _at(day: date, t: time) -> datetime:
    return datetime.combine(day, t, tzinfo=IST)


def _day_start(ctx: CheckContext) -> datetime:
    return _at(ctx.now.date(), time(0, 0))


def _j(v: Any) -> Any:
    """JSON-safe evidence value."""
    if isinstance(v, datetime):
        return _ist(v).isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return v


def _evidence(row: dict[str, Any]) -> dict[str, Any]:
    return {k: _j(v) for k, v in row.items()}


_PRODUCT_SEGMENT = {"MIS": "Intraday", "INTRADAY": "Intraday", "CNC": "Swing", "DELIVERY": "Swing"}


def _segment(row: dict[str, Any]) -> dict[str, str]:
    """``{"segment": ...}`` for a trade row from its product (NULL is CNC, as the engine treats
    it), else ``{}`` so the finding counts under every segment of its check (never hidden)."""
    if "product" not in row:
        return {}
    seg = _PRODUCT_SEGMENT.get(str(row["product"] or "CNC").upper())
    return {"segment": seg} if seg else {}


def _label(mode: Mode) -> str:
    return mode.upper()
