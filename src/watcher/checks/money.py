"""Money checks (read-only): closed trades without P&L, P&L that does not add up, fills outside
their 5-minute bar, losses beyond planned risk, and a stale or gappy reconciliation.

``paper_trades`` is mode ``paper`` and ``trades`` is mode ``live``. Timestamps are UTC in the DB
and are converted to IST before any comparison. Directions are stored lower-case (``long`` /
``short``). A missing config key raises KeyError, which ``run_check`` reports as UNKNOWN.
"""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from typing import Any

from src.watcher.checks._common import (
    TABLES,
    Rows,
    _at,
    _evidence,
    _ist,
    _j,
    _label,
    _segment,
)
from src.watcher.types import CheckContext, Finding, Mode, ReadDB, Severity


class _TradeCheck:
    """Reads the same columns from both trade tables, filtered in SQL."""

    group = "money"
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
        self,
        severity: Severity,
        mode: Mode,
        table: str,
        row: dict[str, Any],
        text: str,
        **extra: Any,
    ) -> Finding:
        return Finding(
            check_id=self.id,
            severity=severity,
            mode=mode,
            subject=f"{table}#{row['id']}",
            message=f"{_label(mode)} {text} ({table}#{row['id']})",
            evidence={**_evidence(row), **_segment(row), **extra},
        )


def _since(ctx: CheckContext) -> datetime:
    """Start (IST midnight) of the ``lookback_days`` window, so a fault from earlier days is
    still found while the watcher was down and an open incident does not resolve at midnight."""
    day = ctx.now.date() - timedelta(days=ctx.cfg["lookback_days"])
    return _at(day, time(0, 0))


def _num(v: Any) -> float:
    return float(v) if v is not None else 0.0


class ClosedMissingPnl(_TradeCheck):
    id = "money.closed_missing_pnl"
    interval_s = 900
    _columns = "id, symbol, product, exit_timestamp, updated_at, pnl_realized, exit_price"
    # A CLOSED row with no exit_timestamp has no date of its own: bound it by updated_at.
    _where = (
        "order_state = 'CLOSED' AND COALESCE(exit_timestamp, updated_at) >= $1 "
        "AND (pnl_realized IS NULL OR exit_price IS NULL OR exit_timestamp IS NULL)"
    )

    def _args(self, ctx: CheckContext) -> tuple[Any, ...]:
        return (_since(ctx),)

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        out: list[Finding] = []
        for table, mode in TABLES:
            for row in data[table]:
                missing = [
                    name
                    for name, col in (
                        ("P&L", "pnl_realized"),
                        ("exit price", "exit_price"),
                        ("exit time", "exit_timestamp"),
                    )
                    if row[col] is None
                ]
                if missing:
                    out.append(
                        self._finding(
                            "P2",
                            mode,
                            table,
                            row,
                            f"{row['symbol']} closed without {' and '.join(missing)}",
                        )
                    )
        return out


def _sign(direction: Any) -> int:
    d = str(direction).lower()
    if d in ("long", "buy"):
        return 1
    if d in ("short", "sell"):
        return -1
    raise ValueError(f"unknown trade direction {direction!r}")


class PnlMismatch(_TradeCheck):
    """Recomputes P&L the way the engine books it. ``pnl_realized`` = last leg net of its own
    costs + ``partial_pnl_booked`` (already net of the partial slices' own costs), while
    ``charges_taxes`` is the WHOLE trade's cost. So with ``gross`` = (exit - fill) x remaining
    ``quantity`` x sign, the stored P&L lies between ``gross + partial - charges`` (all costs on
    the last leg) and ``gross + partial`` (none), whatever the split. The same-day live sweep
    (closed_fill_sweep.py) rewrites the row as ONE blended leg over the full quantity, so
    ``(exit - fill) x (quantity + partial_qty_booked) x sign - charges`` is also accepted.
    Anything outside every form by more than ``tolerance_pct`` of notional is a finding. Match
    rates on the last 50 CLOSED rows per table are in the task-8 report. ``run_due`` skips a
    check set ``"enabled": false`` in config."""

    id = "money.pnl_mismatch"
    interval_s = 900
    _columns = (
        "id, symbol, product, direction, fill_price, exit_price, quantity, original_quantity, "
        "partial_qty_booked, charges_taxes, partial_pnl_booked, pnl_realized"
    )
    _where = "order_state = 'CLOSED' AND exit_timestamp >= $1"

    def _args(self, ctx: CheckContext) -> tuple[Any, ...]:
        return (_since(ctx),)

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        tol = ctx.cfg["tolerance_pct"] / 100
        out: list[Finding] = []
        for table, mode in TABLES:
            for row in data[table]:
                if row["pnl_realized"] is None or row["exit_price"] is None:
                    continue  # money.closed_missing_pnl reports these
                sign = _sign(row["direction"])
                fill, qty = _num(row["fill_price"]), _num(row["quantity"])
                move = (_num(row["exit_price"]) - fill) * sign
                charges, partial = _num(row["charges_taxes"]), _num(row["partial_pnl_booked"])
                high = move * qty + partial
                low = high - charges
                sweep = move * (qty + _num(row["partial_qty_booked"])) - charges
                actual = _num(row["pnl_realized"])
                slack = tol * fill * _num(row["original_quantity"] or row["quantity"])
                if slack <= 0 or low - slack <= actual <= high + slack:
                    continue
                if abs(actual - sweep) <= slack:
                    continue
                out.append(
                    self._finding(
                        "P2",
                        mode,
                        table,
                        row,
                        f"{row['symbol']} P&L {actual:.2f} outside recomputed "
                        f"{low:.2f} to {high:.2f}",
                        expected_low=round(low, 2),
                        expected_high=round(high, 2),
                        expected_sweep=round(sweep, 2),
                    )
                )
        return out


class FillOutsideBar:
    """A fill must sit inside the 5-minute bar it happened in, within a tolerance. Live fills
    use ``tolerance_pct``. Paper MARKET fills move up to 0.3% against the bar by design
    (``FillSimulator.DEFAULT_MAX_SLIPPAGE_PCT``), so paper uses ``paper_tolerance_pct``
    (that 0.3% plus ``tolerance_pct``). A fill with no complete candle is skipped."""

    id = "money.fill_outside_bar"
    group = "money"
    interval_s = 900
    _sql = (
        "SELECT t.id, t.symbol, t.product, t.fill_price, t.fill_timestamp, k.low, k.high "
        "FROM {table} t LEFT JOIN ohlcv_candles k ON k.symbol = t.symbol AND k.timeframe = '5m' "
        "AND k.ts = to_timestamp(floor(extract(epoch FROM t.fill_timestamp) / 300) * 300) "
        "AND k.ts + interval '5 minutes' <= $2 "
        "WHERE t.fill_timestamp >= $1 AND t.fill_price IS NOT NULL"
    )

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        return {
            table: await db.fetch(self._sql.format(table=table), _since(ctx), ctx.now)
            for table, _ in TABLES
        }

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        out: list[Finding] = []
        for table, mode in TABLES:
            tol = ctx.cfg["paper_tolerance_pct" if mode == "paper" else "tolerance_pct"] / 100
            for row in data[table]:
                if row["low"] is None or row["high"] is None:
                    continue  # no candle: cannot judge, not a finding
                fill, low, high = _num(row["fill_price"]), _num(row["low"]), _num(row["high"])
                if fill < low * (1 - tol):
                    side = f"below the bar low {low:g}"
                elif fill > high * (1 + tol):
                    side = f"above the bar high {high:g}"
                else:
                    continue
                at = _ist(row["fill_timestamp"]).strftime("%H:%M")
                out.append(
                    Finding(
                        check_id=self.id,
                        severity="P2",
                        mode=mode,
                        subject=f"{table}#{row['id']}",
                        message=(
                            f"{_label(mode)} {row['symbol']} fill {fill:g} at {at} is {side} "
                            f"({table}#{row['id']})"
                        ),
                        evidence={**_evidence(row), **_segment(row)},
                    )
                )
        return out


class LossBeyondRisk(_TradeCheck):
    """P1: a trade closed in the window with a loss beyond ``loss_risk_multiple`` x its planned
    risk. P2 when no planned risk can be worked out.

    Planned risk is ``actual_risk_rupees`` when present. The engine never writes that column on
    closed rows, so otherwise it is ``max(|fill - initial_sl|, |intended_price - initial_sl|) x
    original_quantity``: the engine re-anchors the stop to the fill (saving only ``current_sl``),
    so a fill better than the signal price shrinks ``|fill - initial_sl|`` while the real stop
    distance stays the signal's. A ``initial_sl`` that is NULL or 0 counts as missing."""

    id = "money.loss_beyond_risk"
    interval_s = 300
    _columns = (
        "id, symbol, product, pnl_realized, actual_risk_rupees, fill_price, intended_price, "
        "initial_sl, original_quantity"
    )
    _where = "order_state = 'CLOSED' AND exit_timestamp >= $1 AND pnl_realized < 0"

    def _args(self, ctx: CheckContext) -> tuple[Any, ...]:
        return (_since(ctx),)

    @staticmethod
    def _planned_risk(row: dict[str, Any]) -> tuple[float, str]:
        risk = _num(row["actual_risk_rupees"])
        if risk > 0:
            return risk, "actual_risk_rupees"
        sl = _num(row["initial_sl"])
        if sl <= 0:
            return 0.0, "initial_sl"
        distance = max(
            abs(_num(row["fill_price"]) - sl),
            abs(_num(row["intended_price"]) - sl) if row["intended_price"] is not None else 0.0,
        )
        return distance * _num(row["original_quantity"]), "initial_sl"

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        mult = ctx.cfg["loss_risk_multiple"]
        out: list[Finding] = []
        for table, mode in TABLES:
            for row in data[table]:
                if row["pnl_realized"] is None:
                    continue
                risk, source = self._planned_risk(row)
                pnl = _num(row["pnl_realized"])
                if risk <= 0:
                    if pnl < 0:
                        out.append(
                            self._finding(
                                "P2",
                                mode,
                                table,
                                row,
                                f"{row['symbol']} lost {-pnl:.0f} with no planned risk recorded",
                                risk_source="none",
                            )
                        )
                    continue
                if pnl >= -mult * risk:
                    continue
                out.append(
                    self._finding(
                        "P1",
                        mode,
                        table,
                        row,
                        f"{row['symbol']} lost {-pnl:.0f}, {-pnl / risk:.1f}x its planned risk "
                        f"{risk:.0f}",
                        risk_rupees=round(risk, 2),
                        risk_source=source,
                    )
                )
        return out


def _gaps(raw: Any) -> list[Any] | dict[str, Any]:
    """``reconciliation_log.gaps`` is JSONB, which asyncpg returns as text. Clean is ``[]``."""
    val = json.loads(raw) if isinstance(raw, str | bytes) else raw
    return val or []


class ReconStaleOrGaps:
    id = "money.recon_stale_or_gaps"
    group = "money"
    interval_s = 120

    async def fetch(self, db: ReadDB, ctx: CheckContext) -> Rows:
        return {
            "reconciliation_log": await db.fetch(
                "SELECT id, ran_at, gaps FROM reconciliation_log ORDER BY ran_at DESC LIMIT 1"
            )
        }

    def judged(self, data: Rows, ctx: CheckContext) -> bool:
        """The stale-run part (a P1) only looks in session; it vanishes at the close."""
        return ctx.in_session

    def evaluate(self, data: Rows, ctx: CheckContext) -> list[Finding]:
        rows = data["reconciliation_log"]
        if not rows:
            raise ValueError("reconciliation_log has no rows")
        row = rows[0]
        out: list[Finding] = []
        age: timedelta = ctx.now - _ist(row["ran_at"])
        if ctx.in_session and age > timedelta(minutes=ctx.cfg["stale_minutes"]):
            out.append(
                Finding(
                    check_id=self.id,
                    severity="P1",
                    mode="system",
                    subject="reconciliation:stale",
                    message=(
                        f"SYSTEM reconciliation has not run for {int(age.total_seconds() // 60)} "
                        f"min (last {_ist(row['ran_at']):%H:%M})"
                    ),
                    evidence={"ran_at": _j(row["ran_at"]), "age_s": int(age.total_seconds())},
                )
            )
        gaps = _gaps(row["gaps"])
        if isinstance(gaps, list):
            for gap in gaps:
                g = gap if isinstance(gap, dict) else {"raw": gap}
                kind, sym = g.get("kind", "GAP"), g.get("symbol", "?")
                broker = g.get("broker") or "primary"
                # A broker position the DB does not know is the owner's own holding in most
                # cases (the reconciler lists it for the dashboard): worth a P2 look in
                # session, not a P1 and not out of hours. Any other kind is a P1 at any time.
                orphan = kind == "ORPHANED_BROKER_POSITION"
                if orphan and not ctx.in_session:
                    continue
                out.append(
                    Finding(
                        check_id=self.id,
                        severity="P2" if orphan else "P1",
                        mode="live",
                        subject=f"reconciliation:{broker}:{kind}:{sym}",
                        message=(
                            f"LIVE reconciliation gap {kind} {sym} on {broker} "
                            f"(broker qty {g.get('broker_qty')}, DB qty {g.get('db_qty')})"
                        ),
                        evidence=_evidence(g),
                    )
                )
        elif gaps:
            out.append(
                Finding(
                    check_id=self.id,
                    severity="P1",
                    mode="live",
                    subject=f"reconciliation_log#{row['id']}",
                    message=f"LIVE reconciliation reports gaps ({', '.join(gaps)})",
                    evidence={"gaps": gaps},
                )
            )
        return out
