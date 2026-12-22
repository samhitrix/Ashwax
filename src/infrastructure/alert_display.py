"""Plain-language wording and LIVE / PAPER / SYSTEM tagging for dashboard alerts.

Builds the optional ``display`` dict an alert carries to the Alerts tab. Presentation only: nothing
here may change what is traded or whether an alert is raised, and nothing here raises to a caller.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from src.notifications.events import EventKind, NotificationEvent

_REGISTRY_PATH = Path(__file__).resolve().parents[2] / "config" / "strategies_registry.json"

_REASONS = {
    "already_traded_today": "This stock was already traded today.",
    "g9_no_verdict": "The AI reviewer did not give a verdict.",
    "ttl_expired": "No valid entry before the idea ran out of time.",
}
_AGENTS = {"llm_intraday_agent": "LLM Intraday", "llm_swing_agent": "LLM Swing"}


def make(
    mode: str = "",
    segment: str = "",
    title: str = "",
    reason: str = "",
    action: str = "",
    details: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return a display dict with the empty keys left out."""
    fields = {
        "mode": mode,
        "segment": str(segment or ""),
        "title": title,
        "reason": reason,
        "action": action,
        "details": details,
    }
    return {k: v for k, v in fields.items() if v}


def mode_of(is_paper: bool | None) -> str:
    """LIVE / PAPER for a known flag, empty when it is not known."""
    if is_paper is None:
        return ""
    return "PAPER" if is_paper else "LIVE"


def strategy_mode(name: str) -> str:
    """The strategy's registry execution mode, or empty when the registry cannot say."""
    try:
        data = json.loads(_REGISTRY_PATH.read_text(encoding="utf-8"))
        for entry in data.get("strategies", []):
            if name and entry.get("name") == name:
                return {"live": "LIVE", "paper": "PAPER"}.get(entry.get("execution_mode"), "")
    except Exception:  # noqa: BLE001 -- no tag is better than a failed alert
        pass
    return ""


def _rupees(number: str) -> str:
    return f"₹{float(number.replace(',', '')):,.2f}"


def plain_reason(reason: str, detail: str = "") -> tuple[str, dict[str, str]]:
    """Turn an internal reason code (+ its detail text) into a sentence and labelled values."""
    text = f"{reason} {detail}"
    drift = re.search(
        r"entry_drift (\d+(?:\.\d+)?)% > (\d+(?:\.\d+)?)%"
        r"(?: \(close (\d+(?:\.\d+)?) vs idea (\d+(?:\.\d+)?)\))?",
        text,
    )
    if drift:
        moved, limit, close, idea = drift.groups()
        details = {"Idea": _rupees(idea), "Last price": _rupees(close)} if close else {}
        return f"Price moved {moved}% away from the idea price. The limit is {limit}%.", details
    last = re.search(r"last step: \S+ \S+: (\w+)", detail)
    code = last.group(1) if reason == "ttl_expired" and last else reason
    if code in _REASONS:
        return _REASONS[code], {}
    words = code.replace("_", " ").strip()
    return (f"{words[:1].upper()}{words[1:]}." if words else ""), {}


def _agent_label(name: str) -> str:
    return _AGENTS.get(name, name.replace("_", " ").title())


def _funnel(ev: NotificationEvent) -> dict[str, Any]:
    agent = str(ev.get("agent") or "")
    outcome = str(ev.get("outcome") or "")
    detail = str(ev.get("detail") or "")
    reason, details = plain_reason(str(ev.get("reason") or ""), detail)
    title = f"{ev.symbol} trade idea {outcome}".strip()
    if outcome == "expired":
        again = "new " if "already_traded_today" in detail else ""
        title += f", no {again}order placed"
    waited = re.search(r"idea aged (\d+) min", detail)
    if waited:
        details["Waited"] = f"{waited.group(1)} min"
    if agent:
        details["Strategy"] = _agent_label(agent)
    segment = "SWING" if "swing" in agent else "INTRADAY" if "intraday" in agent else ""
    # ev.is_paper is hard-coded True by the funnel; the agent's registry entry is the real mode.
    return make(strategy_mode(agent), segment, title, reason, details=details)


def _calm(title: str) -> str:
    head, sep, tail = title.partition(": ")
    return f"{head.capitalize()}{sep}{tail}" if head.isupper() else title


def _strategy_error(ev: NotificationEvent) -> dict[str, Any]:
    strategy = str(ev.get("strategy") or "")
    mode = strategy_mode(strategy)
    if not mode:
        # is_paper=True is a filler value at several hook sites; trust it only for a real trade id.
        if not ev.is_paper:
            mode = "LIVE"
        elif ev.agent_trade_id:
            mode = "PAPER"
    title = _calm(str(ev.get("title") or ""))
    if not title and strategy:
        title = f"{_agent_label(strategy)} could not look for trades"
    return make(mode, ev.segment, title, str(ev.get("reason") or ""))


def _llm_health(ev: NotificationEvent) -> dict[str, Any]:
    failures = [str(f) for f in (ev.get("failures") or [])]
    first = failures[0] if failures else ""
    provider = re.match(r"provider (\w+)", first)
    trigger = str(ev.get("trigger") or "").strip()
    title = "AI health check found a problem"
    if provider:
        title = f"{provider.group(1).capitalize()} AI did not answer the {trigger} check"
    reason = first.split("{")[0].strip()
    if "504" in first or "DEADLINE_EXCEEDED" in first:
        reason = "The request timed out (error 504)."
    details = {"Also": f"{len(failures) - 1} more"} if len(failures) > 1 else None
    return make("SYSTEM", title=title, reason=reason, details=details)


def _entry_rejected(ev: NotificationEvent) -> dict[str, Any]:
    note = str(ev.get("note") or ev.get("error") or "")
    if note == "broker rejected the order":
        note = ""
    title = f"{ev.symbol or ev.agent_trade_id} order rejected by the broker"
    return make(mode_of(ev.is_paper), ev.segment, title, note)


def _trade_review(ev: NotificationEvent) -> dict[str, Any]:
    modes = ev.get("modes") or {}
    parts = [
        f"{tag} today Rs {float(m['day_total']):,.0f}, {ev.get('days')} days Rs {float(m['window_total']):,.0f}"
        for tag, m in (("Live", modes.get("live")), ("Paper", modes.get("paper")))
        if m
    ]
    details = {}
    for tag, key in (("Live", "live"), ("Paper", "paper")):
        top = (modes.get(key) or {}).get("top") or []
        if top:
            details[f"{tag} worst"] = f"{top[0][0]} Rs {float(top[0][1]):,.0f}"
    if ev.get("stuck_intents"):
        details["Stuck order intents"] = str(ev.get("stuck_intents"))
    return make(
        "SYSTEM",
        title=f"Trade review {ev.get('date')}",
        reason=" | ".join(parts),
        details=details or None,
    )


_BY_KIND = {
    EventKind.TRADE_REVIEW: _trade_review,
    EventKind.LLM_FUNNEL: _funnel,
    EventKind.STRATEGY_ERROR: _strategy_error,
    EventKind.LLM_HEALTH: _llm_health,
    EventKind.ENTRY_REJECTED: _entry_rejected,
}


def from_event(ev: NotificationEvent) -> dict[str, Any]:
    """Display fields for a notification mirrored onto the Alerts tab. Never raises."""
    try:
        if ev.get("display"):
            return dict(ev.get("display"))
        handler = _BY_KIND.get(ev.kind)
        return handler(ev) if handler else {}
    except Exception:  # noqa: BLE001 -- wording must never cost us the alert itself
        return {}


_WEEKLY = re.compile(r"^([A-Z&-]+?)\d{2}([1-9OND])(\d{2})(\d+)(CE|PE)$")
_MONTHLY = re.compile(
    r"^([A-Z&-]+?)\d{2}(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)([\d.]+)(CE|PE)$"
)
_MONTH_NAMES = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _contract(symbol: str) -> tuple[str, str, str] | None:
    """(underlying, "12500 PE", "22 Dec") for an index/stock option symbol, else None."""
    if m := _MONTHLY.match(symbol):
        name, month, strike, kind = m.groups()
        return name, f"{strike} {kind}", month.capitalize()
    if m := _WEEKLY.match(symbol):
        name, month, day, strike, kind = m.groups()
        index = {"O": 10, "N": 11, "D": 12}.get(month) or int(month)
        return name, f"{strike} {kind}", f"{int(day)} {_MONTH_NAMES[index - 1]}"
    return None


def unmanaged(symbol: str, broker: str) -> dict[str, Any]:
    """Display for a live broker position this system did not open."""
    contract = _contract(symbol)
    what, segment, details = symbol, "INTRADAY", None
    if contract:
        what, leg, expiry = contract
        segment, details = "OPTIONS", {"Leg": leg, "Expiry": expiry}
    return make(
        "LIVE",
        segment,
        f"Unmanaged {what} position",
        "The system did not open this position and has no stop or exit on it.",
        f"Check it on {broker_label(broker)}.",
        details,
    )


def broker_label(broker: str) -> str:
    return broker.replace("_", " ").title()


def _desk_block(text: str) -> str:
    cap = re.search(r"open positions (\d+) >= cap (\d+)", text)
    if cap:
        return f"Already {cap.group(1)} options positions open, and the limit is {cap.group(2)}."
    reason = re.search(r"reason=(.*?)(?: -- |$)", text)
    return reason.group(1) if reason else text


def for_desk_text(text: str, mode: str) -> dict[str, Any]:
    """Display for the seller desk's entered / not entered / no-entry-for-N-minutes alerts."""
    who = {"Strategy": "Seller Desk"}
    if m := re.match(r"Seller desk (\w+) (\w+): entered (\d+) lot\(s\) -- (.*)", text):
        und, strategy, lots, notes = m.groups()
        details = dict(who)
        reason = notes
        wing = re.search(r"wing narrowed to fit budget \(1-lot max loss now Rs([\d,]+)\)", notes)
        if wing and notes == wing.group(0):
            reason = "The protective strike was moved closer to fit the risk budget."
            details = {"Max loss per lot": f"₹{wing.group(1)}", **who}
        title = f"{und} {strategy.replace('_', ' ')} opened, {lots} lots"
        return make(mode, "OPTIONS", title, reason, details=details)
    if m := re.match(r"Seller desk (\w+) (\w+): not entered -- (.*)", text):
        und, strategy, why = m.groups()
        title = f"{und} {strategy.replace('_', ' ')} not opened"
        return make(mode, "OPTIONS", title, _desk_block(why), details=who)
    if m := re.match(
        r"Seller desk \(\w+\) (?:\w+:)?(\w+): no entry for (\d+) min, (\d+) cycles refused today\. "
        r"Last reason: (.*)",
        text,
    ):
        und, minutes, times, why = m.groups()
        return make(
            mode,
            "OPTIONS",
            f"No {und} entry for {minutes} minutes",
            _desk_block(why),
            details={"Refused today": f"{times} times", **who},
        )
    return make(mode, "OPTIONS")
