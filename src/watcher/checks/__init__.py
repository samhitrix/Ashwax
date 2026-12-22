"""Registered watcher checks."""

from __future__ import annotations

from src.watcher.checks import liveness, logs, money, orders
from src.watcher.types import Check

ALL_CHECKS: list[Check] = [
    orders.Unfilled(),
    orders.NoStop(),
    orders.MisPastFlatBy(),
    orders.OptionsPastExpiry(),
    orders.DuplicateSymbol(),
    orders.OutsideWindow(),
    money.ClosedMissingPnl(),
    money.PnlMismatch(),
    money.FillOutsideBar(),
    money.LossBeyondRisk(),
    money.ReconStaleOrGaps(),
    liveness.EngineHeartbeat(),
    liveness.LoopDead(),
    liveness.LoopStale(),
    liveness.CandlesStale(),
    liveness.TelegramFailures(),
    logs.ErrorBurst(logs.SCANNER),
    logs.RepeatException(logs.SCANNER),
    logs.NewException(logs.SCANNER, logs.STATE),
    logs.TelegramParse(logs.SCANNER),
    logs.BrokerAuth(logs.SCANNER),
    logs.StrategyBlocked(logs.SCANNER),
]
