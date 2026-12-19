"""Fix-mode settings: which fix actions exist and whether one may run.

Shared by the watcher, the dashboard API and the engine, so it imports neither a web framework
nor any broker, order, risk or strategy code. State lives in ``watcher_state``: key ``mode``
(``alert`` or ``fix``) and key ``fix_on:<action>`` (``1`` = on). Every read fails closed: a
missing, unreadable or unexpected value means alert mode and switch off.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

MODES = ("alert", "fix")
MODE_KEY = "mode"


class StateReader(Protocol):
    async def get_state(self, key: str) -> str | None: ...


@dataclass(frozen=True)
class FixAction:
    key: str
    label: str
    hint: str
    check_ids: tuple[str, ...]


FIX_ACTIONS: dict[str, FixAction] = {
    a.key: a
    for a in (
        FixAction(
            "token_check_now",
            "Check the broker login now",
            "Runs the broker token check now instead of waiting for its next turn.",
            ("logs.broker_auth",),
        ),
    )
}

DENIED_PREFIXES = ("orders.", "money.")


def action_for(check_id: str) -> str | None:
    """The fix action for a check, or None when the check is denied or unknown."""
    if check_id.startswith(DENIED_PREFIXES):
        return None
    return next((a.key for a in FIX_ACTIONS.values() if check_id in a.check_ids), None)


def switch_key(action: str) -> str:
    """The ``watcher_state`` key of one action's on/off switch."""
    return f"fix_on:{action}"


def parse_mode(value: Any) -> str:
    """A stored mode value as a mode; anything but exactly ``fix`` is ``alert``."""
    return "fix" if value == "fix" else "alert"


def parse_switch(value: Any) -> bool:
    """A stored switch value as on/off; only the text ``1`` is on."""
    return isinstance(value, str) and value == "1"


async def get_mode(store: StateReader) -> str:
    """The stored mode, or ``alert`` when it cannot be read."""
    try:
        return parse_mode(await store.get_state(MODE_KEY))
    except Exception:
        return "alert"


async def fix_denial(cfg: Any, store: StateReader, action: str) -> str | None:
    """Why ``action`` may not run now, in words for the user, or None when every gate is open."""
    if action not in FIX_ACTIONS:
        return "there is no such fix action"
    if getattr(getattr(cfg, "fix", None), "enabled", False) is not True:
        return "Fix mode is switched off in config/watcher.json (fix.enabled is not true)"
    if await get_mode(store) != "fix":
        return "The watcher is in alert mode"
    try:
        on = parse_switch(await store.get_state(switch_key(action)))
    except Exception:
        on = False
    return None if on else f'The switch for "{FIX_ACTIONS[action].label}" is off'


async def fix_allowed(cfg: Any, store: StateReader, action: str) -> bool:
    """True only if config ``fix.enabled``, mode ``fix`` and the action's switch are all on."""
    return await fix_denial(cfg, store, action) is None
