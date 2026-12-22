"""Dashboard tiles: which segment each check and each finding belongs to."""

from __future__ import annotations

import json
from typing import Any

SEGMENTS: tuple[str, ...] = ("Swing", "Intraday", "Options", "System", "Logs")
_TRIO = ("Swing", "Intraday", "Options")

# Checks that judge only inside market hours (see each check's ``judged``): NOT_JUDGED from one of
# these means "outside its hours", never a fault, so it does not hold a tile off OK. A NOT_JUDGED
# from any other check (engine down, loop owned by another check) still does.
MARKET_HOURS_ONLY: frozenset[str] = frozenset(
    {
        "orders.unfilled",
        "money.recon_stale_or_gaps",
        "live.candles_stale",
        "logs.broker_auth",
        "logs.strategy_blocked",
    }
)

CHECK_SEGMENTS: dict[str, tuple[str, ...]] = {
    "orders.unfilled": _TRIO,
    "orders.no_stop": _TRIO,
    "orders.mis_past_flat_by": ("Intraday",),
    "orders.options_past_expiry": ("Options",),
    "orders.duplicate_symbol": _TRIO,
    "orders.outside_window": _TRIO,
    "money.closed_missing_pnl": _TRIO,
    "money.pnl_mismatch": _TRIO,
    "money.fill_outside_bar": _TRIO,
    "money.loss_beyond_risk": _TRIO,
    "money.recon_stale_or_gaps": _TRIO,
    "live.engine_heartbeat": ("System",),
    "live.loop_dead": ("System",),
    "live.loop_stale": ("System",),
    "live.candles_stale": ("System",),
    "live.telegram_failures": ("System",),
    "logs.error_burst": ("Logs",),
    "logs.repeat_exception": ("Logs",),
    "logs.new_exception": ("Logs",),
    "logs.broker_auth": ("Logs",),
    "logs.strategy_blocked": ("Logs",),
    "logs.telegram_parse": ("Logs",),
}


def as_dict(evidence: Any) -> dict[str, Any]:
    """Incident evidence is JSONB; the driver may hand it over as text."""
    if isinstance(evidence, str | bytes):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            return {}
    return evidence if isinstance(evidence, dict) else {}


def segments_of_finding(check_id: str, evidence: dict[str, Any]) -> tuple[str, ...]:
    """Segments a finding counts under: its own ``evidence["segment"]`` (a name or a list of
    names) when it names real segments, else every segment of its check, so it is never hidden."""
    raw = evidence.get("segment")
    told = [raw] if isinstance(raw, str) else list(raw) if isinstance(raw, list | tuple) else []
    own = tuple(s for s in SEGMENTS if s in told)
    return own or CHECK_SEGMENTS.get(check_id, ())
