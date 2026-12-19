"""Order-fault checks (read-only): stuck orders, missing stops, MIS left open, options past expiry,
duplicate symbols and entries outside the trading window.

``paper_trades`` is mode ``paper`` and ``trades`` is mode ``live``. Timestamps are UTC in the DB
and are converted to IST before any comparison. Cut-off times come from ``src.market.sessions``.
A missing config key raises KeyError, which ``run_check`` reports as UNKNOWN (never OK).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from src.market import sessions
from src.market.calendar import is_trading_day
from src.watcher.checks._common import (
    TABLES,
    Rows,
    _at,
    _day_start,
    _evidence,
    _ist,
    _label,
    _segment,
)
from src.watcher.types import CheckContext, Finding, Mode, ReadDB, Severity


def _product(row: dict[str, Any]) -> str:
    """Normalised product: NULL means CNC (as the engine treats it); DELIVERY is CNC and
    INTRADAY is MIS."""
    p = str(row.get("product") or "CNC").upper()
    return {"DELIVERY": "CNC", "INTRADAY": "MIS"}.get(p, p)


def _valid_until(entry: datetime) -> datetime:
    """Close of the session an order placed at ``entry`` is valid for. Mirrors the engine's
    own ``_amo_valid_until`` (orchestrator.py): an order placed after the close, or on a
    non-trading day, is valid for the next trading day's session."""
    close = sessions.regular_close()
    day = entry.date()
    if not is_trading_day(day) or entry.time() >= close:
        day += timedelta(days=1)
    while not is_trading_day(day):
        day += timedelta(days=1)
    return _at(day, close)


def _entered(row: dict[str, Any]) -> datetime | None:
    ts = row.get("entry_timestamp") or row.get("fill_timestamp")
    return _ist(ts) if ts else None


class _TradeCheck:
    """Reads the same columns from both trade tables, filtered by state in SQL."""

    group = "orders"
    id: str
    interval_s: int
    _columns: str
    _where: str

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        args = self._args(ctx)
        return {
            # Table names and column lists are class constants, never user input.
            table: await db.fetch(
                f"SELECT {self._columns} FROM {table} WHERE {self._where}",  # noqa: S608
                *args,
            )
            for table, _ in TABLES
        }

    def _args(self, ctx: CheckContext) -> tuple[Any, ...]:
        return ()

    def _finding(
        self, severity: Severity, mode: Mode, table: str, row: dict[str, Any], text: str
    ) -> Finding:
        return Finding(
            check_id=self.id,
            severity=severity,
            mode=mode,
            subject=f"{table}#{row['id']}",
            message=f"{_label(mode)} {text} ({table}#{row['id']})",
            evidence={**_evidence(row), **self._segment(row)},
        )

    def _segment(self, row: dict[str, Any]) -> dict[str, str]:
        return _segment(row)


class Unfilled(_TradeCheck):
    """Fires only when the ENGINE's own expiry has failed.

    CNC swing entries are LIMIT orders that rest for the whole session they were placed for;
    the engine expires them at that session's close. MIS entries are cancelled by
    ``cancel_entry_if_unfilled`` (20 s) with the 15-minute stale sweep as backstop
    (orchestrator.py ``cleanup_stale_submitted_paper_trades(15)``), so ``mis_minutes`` is
    that 15 plus 5.
    """

    id = "orders.unfilled"
    interval_s = 60
    _columns = "id, symbol, product, entry_timestamp"
    _where = "order_state IN ('SUBMITTED', 'OPEN')"

    def judged(self, data: Rows, ctx: CheckContext) -> bool:
        """The MIS part only looks in session; out of session no unfilled MIS shows as a finding."""
        return ctx.in_session

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        mis_min = timedelta(minutes=ctx.cfg["mis_minutes"])
        cnc_grace = timedelta(minutes=ctx.cfg["cnc_grace_minutes"])
        out: list[Finding] = []
        for table, mode in TABLES:
            for row in data[table]:
                entry = _entered(row)
                if entry is None:
                    continue
                product = _product(row)
                if product == "MIS":
                    if ctx.in_session and ctx.now - entry > mis_min:
                        age = int((ctx.now - entry).total_seconds() // 60)
                        out.append(
                            self._finding(
                                "P1",
                                mode,
                                table,
                                row,
                                f"MIS {row['symbol']} order unfilled for {age} min",
                            )
                        )
                elif product == "CNC":
                    valid_until = _valid_until(entry)
                    if ctx.now > valid_until + cnc_grace:
                        out.append(
                            self._finding(
                                "P1",
                                mode,
                                table,
                                row,
                                f"CNC {row['symbol']} order still unfilled after its session "
                                f"closed {valid_until:%Y-%m-%d %H:%M}",
                            )
                        )
        return out


class NoStop(_TradeCheck):
    id = "orders.no_stop"
    interval_s = 60
    _columns = "id, symbol, product, current_sl, gtt_sl_id, sl_order_id"
    _where = "order_state = 'FILLED'"

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        out: list[Finding] = []
        for table, mode in TABLES:
            for row in data[table]:
                sl = row["current_sl"]
                if sl is None or sl <= 0:
                    why = "has no stop price"
                elif mode == "live" and not (row["gtt_sl_id"] or row["sl_order_id"]):
                    why = "has no stop order at the broker"
                else:
                    continue
                out.append(
                    self._finding(
                        "P1", mode, table, row, f"{_product(row)} {row['symbol']} filled and {why}"
                    )
                )
        return out


class MisPastFlatBy(_TradeCheck):
    id = "orders.mis_past_flat_by"
    interval_s = 60
    _columns = "id, symbol, product, entry_timestamp, fill_timestamp"
    # OPEN rows can hold a partial fill.
    _where = (
        "order_state IN ('FILLED', 'OPEN') "
        "AND UPPER(COALESCE(product, 'CNC')) IN ('MIS', 'INTRADAY')"
    )

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        flat_by = _at(ctx.now.date(), sessions.mis_flat_by())
        deadline = flat_by + timedelta(minutes=ctx.cfg["grace_minutes"])
        out: list[Finding] = []
        for table, mode in TABLES:
            for row in data[table]:
                entry = _entered(row)
                if entry is None:
                    continue
                if entry.date() < ctx.now.date():
                    text = f"MIS {row['symbol']} still open from {entry.date().isoformat()}"
                elif ctx.trading_day and ctx.now > deadline:
                    text = (
                        f"MIS {row['symbol']} still open past flat-by "
                        f"{sessions.mis_flat_by().strftime('%H:%M')}"
                    )
                else:
                    continue
                out.append(self._finding("P1", mode, table, row, text))
        return out


class DuplicateSymbol(_TradeCheck):
    id = "orders.duplicate_symbol"
    interval_s = 60
    _columns = "id, symbol, product, order_state, strategy_name"
    _where = (
        "order_state IN ('FILLED', 'SUBMITTED', 'OPEN') AND symbol IN ("
        "SELECT symbol FROM {table} WHERE order_state IN ('FILLED', 'SUBMITTED', 'OPEN') "
        "GROUP BY symbol HAVING count(*) > 1)"
    )

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        return {
            table: await db.fetch(
                f"SELECT {self._columns} FROM {table} "  # noqa: S608
                f"WHERE {self._where.format(table=table)}"
            )
            for table, _ in TABLES
        }

    @staticmethod
    def _segments(rows: list[dict[str, Any]]) -> dict[str, list[str]]:
        """Segments of the trades, only when every one of them can be told."""
        segs = [_segment(r).get("segment") for r in rows]
        if not all(segs):
            return {}
        return {"segment": [s for s in ("Swing", "Intraday") if s in segs]}

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        out: list[Finding] = []
        for table, mode in TABLES:
            by_symbol: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for row in data[table]:
                by_symbol[row["symbol"]].append(row)
            for symbol, rows in by_symbol.items():
                if len(rows) < 2:
                    continue
                out.append(
                    Finding(
                        check_id=self.id,
                        severity="P1",
                        mode=mode,
                        subject=f"symbol:{symbol}",
                        message=(
                            f"{_label(mode)} {symbol} has {len(rows)} open or submitted trades "
                            f"({', '.join(f'{table}#{r["id"]}' for r in rows)})"
                        ),
                        evidence={
                            "ids": [r["id"] for r in rows],
                            "states": [r["order_state"] for r in rows],
                            "strategies": [r["strategy_name"] for r in rows],
                            **self._segments(rows),
                        },
                    )
                )
        return out


class OutsideWindow(_TradeCheck):
    id = "orders.outside_window"
    interval_s = 300
    # CANCELLED / TIMED_OUT rows never entered a position, so they are not an entry fault.
    _columns = "id, symbol, order_state, entry_timestamp"
    _where = (
        "UPPER(COALESCE(product, 'CNC')) IN ('MIS', 'INTRADAY') "
        "AND order_state IN ('SUBMITTED', 'OPEN', 'FILLED', 'CLOSED') "
        "AND entry_timestamp >= $1"
    )

    def _args(self, ctx: CheckContext) -> tuple[Any, ...]:
        return (_day_start(ctx),)

    def _segment(self, row: dict[str, Any]) -> dict[str, str]:
        return {"segment": "Intraday"}  # the SQL above selects only MIS rows

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        today = ctx.now.date()
        opened, last = sessions.regular_open(), sessions.last_entry_by()
        out: list[Finding] = []
        for table, mode in TABLES:
            for row in data[table]:
                entry = _entered(row)
                if entry is None or entry.date() != today:
                    continue
                t = entry.time()
                if t < opened or t > last:
                    out.append(
                        self._finding(
                            "P2",
                            mode,
                            table,
                            row,
                            f"MIS {row['symbol']} entered at {t.strftime('%H:%M')}, outside "
                            f"{opened.strftime('%H:%M')}-{last.strftime('%H:%M')}",
                        )
                    )
        return out


class OptionsPastExpiry:
    id = "orders.options_past_expiry"
    group = "orders"
    interval_s = 300

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        return {
            "options_positions": await db.fetch(
                "SELECT position_id, underlying, strategy_type, expiry, is_paper, opened_at "
                "FROM options_positions WHERE status = 'OPEN'"
            )
        }

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        today = ctx.now.date()
        close = _at(today, sessions.expiring_contract_close())
        deadline = close + timedelta(minutes=ctx.cfg["grace_minutes"])
        out: list[Finding] = []
        for row in data["options_positions"]:
            expiry: date = row["expiry"]
            if expiry < today:
                why = f"expired {expiry.isoformat()}"
            elif expiry == today and ctx.now > deadline:
                why = f"expired today, past {sessions.expiring_contract_close():%H:%M}"
            else:
                continue
            mode: Mode = "paper" if row["is_paper"] else "live"
            out.append(
                Finding(
                    check_id=self.id,
                    severity="P1",
                    mode=mode,
                    subject=f"options_positions#{row['position_id']}",
                    message=(
                        f"{_label(mode)} {row['underlying']} {row['strategy_type']} position still "
                        f"open, {why} (options_positions#{row['position_id']})"
                    ),
                    evidence={**_evidence(row), "segment": "Options"},
                )
            )
        return out
