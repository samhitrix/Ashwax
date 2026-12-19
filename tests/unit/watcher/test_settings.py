"""Fix-mode settings: three gates, all closed by default, every bad read closed too."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
from src.watcher import settings
from src.watcher.checks import ALL_CHECKS
from src.watcher.config import ROOT, FixConfig, load_watcher_config
from src.watcher.settings import FIX_ACTIONS, action_for, fix_allowed, get_mode
from src.watcher.status import fix_summary


class _Store:
    def __init__(self, state: dict[str, Any] | None = None, fail: Exception | None = None) -> None:
        self.state, self.fail = state or {}, fail

    async def get_state(self, key: str) -> Any:
        if self.fail is not None:
            raise self.fail
        return self.state.get(key)


class _Cfg:
    def __init__(self, enabled: Any) -> None:
        self.fix = FixConfig(enabled=enabled)


def _open(action: str = "token_check_now") -> _Store:
    return _Store({"mode": "fix", f"fix_on:{action}": "1"})


# --- mode -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_mode_is_alert() -> None:
    assert await get_mode(_Store()) == "alert"


@pytest.mark.asyncio
async def test_stored_fix_mode_is_read() -> None:
    assert await get_mode(_Store({"mode": "fix"})) == "fix"


@pytest.mark.parametrize("value", ["alert", "", "FIX", " fix", "fix ", "auto", "1", 1, True, None])
@pytest.mark.asyncio
async def test_unexpected_mode_value_is_alert(value: Any) -> None:
    assert await get_mode(_Store({"mode": value})) == "alert"


@pytest.mark.asyncio
async def test_unreadable_mode_is_alert() -> None:
    assert await get_mode(_Store(fail=RuntimeError("db down"))) == "alert"


# --- the three gates ------------------------------------------------------------------------


@pytest.mark.parametrize("action", sorted(FIX_ACTIONS))
@pytest.mark.asyncio
async def test_all_three_gates_open_allows_the_action(action: str) -> None:
    assert await fix_allowed(_Cfg(True), _open(action), action) is True


@pytest.mark.asyncio
async def test_master_off_blocks() -> None:
    assert await fix_allowed(_Cfg(False), _open(), "token_check_now") is False


@pytest.mark.parametrize("master", ["true", 1, None])
@pytest.mark.asyncio
async def test_non_boolean_master_blocks(master: Any) -> None:
    assert await fix_allowed(_Cfg(master), _open(), "token_check_now") is False


@pytest.mark.asyncio
async def test_cfg_without_a_fix_block_blocks() -> None:
    assert await fix_allowed(object(), _open(), "token_check_now") is False


@pytest.mark.parametrize("mode", [None, "alert", "garbage"])
@pytest.mark.asyncio
async def test_mode_not_fix_blocks(mode: Any) -> None:
    store = _Store({"mode": mode, "fix_on:token_check_now": "1"})
    assert await fix_allowed(_Cfg(True), store, "token_check_now") is False


@pytest.mark.parametrize("switch", [None, "0", "", "true", "yes", 1, True])
@pytest.mark.asyncio
async def test_switch_not_on_blocks(switch: Any) -> None:
    store = _Store({"mode": "fix", "fix_on:token_check_now": switch})
    assert await fix_allowed(_Cfg(True), store, "token_check_now") is False


@pytest.mark.asyncio
async def test_another_actions_switch_does_not_open_this_one() -> None:
    assert await fix_allowed(_Cfg(True), _open("recon_now"), "token_check_now") is False


@pytest.mark.asyncio
async def test_unknown_action_blocks_even_with_a_stored_switch() -> None:
    assert await fix_allowed(_Cfg(True), _open("restart_engine"), "restart_engine") is False


@pytest.mark.asyncio
async def test_unreadable_state_blocks() -> None:
    store = _Store(fail=RuntimeError("db down"))
    assert await fix_allowed(_Cfg(True), store, "token_check_now") is False


@pytest.mark.asyncio
async def test_unreadable_switch_blocks() -> None:
    class Half(_Store):
        async def get_state(self, key: str) -> Any:
            if key == "mode":
                return "fix"
            raise RuntimeError("db down")

    assert await fix_allowed(_Cfg(True), Half(), "token_check_now") is False


# --- which checks may map to an action ------------------------------------------------------


def test_the_only_action() -> None:
    assert {k: a.check_ids for k, a in FIX_ACTIONS.items()} == {
        "token_check_now": ("logs.broker_auth",),
    }
    for key, a in FIX_ACTIONS.items():
        assert a.key == key and a.label and a.hint


def test_action_for() -> None:
    assert action_for("orders.no_stop") is None
    assert action_for("money.pnl_mismatch") is None
    assert action_for("nope") is None
    assert action_for("money.recon_stale_or_gaps") is None
    assert action_for("logs.broker_auth") == "token_check_now"
    assert action_for("live.candles_stale") is None


def test_every_registered_orders_and_money_check_is_denied() -> None:
    mapped = {
        c.id: action_for(c.id) for c in ALL_CHECKS if c.id.startswith(settings.DENIED_PREFIXES)
    }
    assert {k: v for k, v in mapped.items() if v} == {}
    assert len(mapped) > 5


def test_denied_prefix_wins_over_a_wrongly_added_action(monkeypatch) -> None:
    bad = settings.FixAction("bad", "Bad", "bad", ("orders.no_stop", "money.pnl_mismatch"))
    monkeypatch.setattr(settings, "FIX_ACTIONS", {**FIX_ACTIONS, "bad": bad})
    assert action_for("orders.no_stop") is None
    assert action_for("money.pnl_mismatch") is None


def test_settings_imports_no_web_or_trading_code() -> None:
    tree = ast.parse(Path(settings.__file__).read_text(encoding="utf-8"))
    mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    banned = ("fastapi", "src.api", "src.brokers", "src.execution", "src.risk", "src.strategies")
    assert not [m for m in mods if m.startswith(banned)]


# --- what the dashboard is told -------------------------------------------------------------


def test_fix_summary_defaults_closed() -> None:
    out = fix_summary(False, {})
    assert out["mode"] == "alert"
    assert out["fix"]["master"] is False
    assert [a["key"] for a in out["fix"]["actions"]] == list(FIX_ACTIONS)
    assert {a["on"] for a in out["fix"]["actions"]} == {False}


def test_fix_summary_reads_mode_and_switches() -> None:
    out = fix_summary(True, {"mode": "fix", "fix_on:token_check_now": "1", "fix_on:recon_now": "1"})
    assert out["mode"] == "fix" and out["fix"]["master"] is True
    on = {a["key"]: a["on"] for a in out["fix"]["actions"]}
    assert on == {"token_check_now": True}  # a switch left over from a dropped action is ignored
    a = out["fix"]["actions"][0]
    assert a == {
        "key": "token_check_now",
        "label": FIX_ACTIONS["token_check_now"].label,
        "hint": FIX_ACTIONS["token_check_now"].hint,
        "on": True,
        "checkIds": ["logs.broker_auth"],
    }


# --- config block ---------------------------------------------------------------------------


def _load_with(tmp_path: Path, **change: Any) -> Any:
    raw = json.loads((ROOT / "config/watcher.json").read_text(encoding="utf-8"))
    raw.pop("fix", None)
    raw.update(change)
    p = tmp_path / "watcher.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    return load_watcher_config(p)


def test_shipped_fix_block() -> None:
    raw = json.loads((ROOT / "config/watcher.json").read_text(encoding="utf-8"))
    assert raw["fix"] == {"enabled": False, "max_tries_per_day": 2, "verify_after_s": 420}
    assert load_watcher_config().fix == FixConfig(False, 2, 420)


def test_fix_block_switched_on(tmp_path: Path) -> None:
    block = {"enabled": True, "max_tries_per_day": 3, "verify_after_s": 60}
    assert _load_with(tmp_path, fix=block).fix == FixConfig(True, 3, 60)


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"fix": None},
        {"fix": True},
        {"fix": []},
        {"fix": {}},
        {"fix": {"enabled": "true", "max_tries_per_day": 2, "verify_after_s": 120}},
        {"fix": {"enabled": 1, "max_tries_per_day": 2, "verify_after_s": 120}},
        {"fix": {"enabled": True}},
        {"fix": {"enabled": True, "max_tries_per_day": 0, "verify_after_s": 120}},
        {"fix": {"enabled": True, "max_tries_per_day": True, "verify_after_s": 120}},
        {"fix": {"enabled": True, "max_tries_per_day": 2, "verify_after_s": "soon"}},
    ],
)
def test_missing_or_bad_fix_block_is_off(tmp_path: Path, change: dict[str, Any]) -> None:
    assert _load_with(tmp_path, **change).fix.enabled is False
