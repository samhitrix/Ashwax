"""config/watcher.json loader. Strict: a missing key is an error, not a silent default."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PATH = ROOT / "config" / "watcher.json"

_REQUIRED = (
    "enabled",
    "tick_s",
    "check_timeout_s",
    "clear_after_runs",
    "heartbeat_dead_s",
    "notify",
    "checks",
    "loops",
)


@dataclass(frozen=True)
class FixConfig:
    """The ``fix`` block. The defaults are the closed state."""

    enabled: bool = False
    max_tries_per_day: int = 2
    verify_after_s: int = 420


def _fix_config(raw: Any) -> FixConfig:
    """Fail closed: a missing or malformed block is fix switched off, never a load error."""
    if not isinstance(raw, dict) or not isinstance(raw.get("enabled"), bool):
        return FixConfig()
    tries, verify = raw.get("max_tries_per_day"), raw.get("verify_after_s")
    if type(tries) is not int or type(verify) is not int or tries <= 0 or verify <= 0:
        return FixConfig()
    return FixConfig(raw["enabled"], tries, verify)


@dataclass(frozen=True)
class WatcherConfig:
    enabled: bool
    tick_s: int
    check_timeout_s: float
    clear_after_runs: int
    heartbeat_dead_s: int
    notify: dict[str, Any]
    checks: dict[str, Any]
    loops: dict[str, Any]
    fix: FixConfig = FixConfig()


def load_watcher_config(path: Path = DEFAULT_PATH) -> WatcherConfig:
    """Load and validate the watcher config. Raises ValueError on any problem."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"watcher config unreadable: {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"watcher config must be a JSON object: {path}")
    missing = [k for k in _REQUIRED if k not in raw]
    if missing:
        raise ValueError(f"watcher config missing keys: {', '.join(missing)}")
    for key in ("notify", "checks", "loops"):
        if not isinstance(raw[key], dict):
            raise ValueError(f"watcher config key {key} must be an object")
    if not isinstance(raw["enabled"], bool):
        raise ValueError("watcher config key enabled must be true or false")
    for key in ("tick_s", "check_timeout_s", "clear_after_runs", "heartbeat_dead_s"):
        val = raw[key]
        if isinstance(val, bool) or not isinstance(val, int | float) or val <= 0:
            raise ValueError(f"watcher config key {key} must be a positive number")
    from src.watcher.notify import NotifyConfig  # lazy: notify pulls in Telegram and the store

    NotifyConfig.from_dict(raw["notify"])  # a bad notify block is a config error, not a traceback
    return WatcherConfig(
        enabled=raw["enabled"],
        tick_s=int(raw["tick_s"]),
        check_timeout_s=float(raw["check_timeout_s"]),
        clear_after_runs=int(raw["clear_after_runs"]),
        heartbeat_dead_s=int(raw["heartbeat_dead_s"]),
        notify=raw["notify"],
        checks=raw["checks"],
        loops=raw["loops"],
        fix=_fix_config(raw.get("fix")),
    )
