"""Dashboard API: watcher mode and fix switches. The DB is a fake pool; values are made up."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from src.api import server
from src.watcher import config as watcher_config
from src.watcher.config import FixConfig, load_watcher_config


class _Pool:
    """A watcher_state table in a dict. Records every SQL statement it is given."""

    def __init__(self, state: dict[str, str] | None = None, fail: Exception | None = None):
        self.state = dict(state or {})
        self.fail = fail
        self.sql: list[str] = []

    def _go(self, sql: str) -> None:
        self.sql.append(sql)
        if self.fail is not None:
            raise self.fail

    @asynccontextmanager
    async def acquire(self):
        yield self

    async def execute(self, sql: str, *args: Any) -> None:
        self._go(sql)
        assert "INSERT INTO watcher_state" in sql
        self.state[args[0]] = args[1]

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self._go(sql)
        return {"age": 5.0}

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self._go(sql)
        if "watcher_state" in sql:
            return [{"key": k, "value": v} for k, v in self.state.items()]
        return []


@pytest.fixture
def pool(monkeypatch) -> _Pool:
    p = _Pool()
    monkeypatch.setattr(server, "_db_pool", p)
    return p


def _master(monkeypatch, on: bool) -> None:
    c = replace(load_watcher_config(), fix=FixConfig(enabled=on))
    monkeypatch.setattr(server, "_watcher_cfg", lambda: c)


@pytest.fixture
def off(monkeypatch) -> None:
    _master(monkeypatch, False)


@pytest.fixture
def on(monkeypatch) -> None:
    _master(monkeypatch, True)


# --- status ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_defaults_to_alert_with_everything_off(pool, off) -> None:
    out = await server.get_watcher_status()
    assert out["mode"] == "alert"
    assert out["fix"]["master"] is False
    assert [a["key"] for a in out["fix"]["actions"]] == ["token_check_now"]
    assert all(
        set(a) == {"key", "label", "hint", "on", "checkIds"} and a["on"] is False
        for a in out["fix"]["actions"]
    )


@pytest.mark.asyncio
async def test_status_shows_stored_mode_and_switches(pool, on) -> None:
    pool.state.update({"mode": "fix", "fix_on:token_check_now": "1", "fix_on:recon_now": "1"})
    out = await server.get_watcher_status()
    assert out["mode"] == "fix" and out["fix"]["master"] is True
    assert {a["key"]: a["on"] for a in out["fix"]["actions"]} == {"token_check_now": True}


@pytest.mark.asyncio
async def test_status_unexpected_stored_values_read_as_closed(pool, on) -> None:
    pool.state.update({"mode": "yolo", "fix_on:token_check_now": "true"})
    out = await server.get_watcher_status()
    assert out["mode"] == "alert"
    assert not any(a["on"] for a in out["fix"]["actions"])


@pytest.mark.asyncio
async def test_status_is_503_when_watcher_state_cannot_be_read(monkeypatch, off) -> None:
    class Broken(_Pool):
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            if "watcher_state" in sql:
                raise RuntimeError("boom")
            return []

    monkeypatch.setattr(server, "_db_pool", Broken())
    resp = await server.get_watcher_status()
    assert resp.status_code == 503


# --- POST /api/watcher/mode -----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [True, False])
async def test_fix_with_the_master_off_is_409_with_the_config_message(pool, off, confirm) -> None:
    with pytest.raises(HTTPException) as ei:
        await server.post_watcher_mode({"mode": "fix", "confirm": confirm})
    assert ei.value.status_code == 409
    assert "config/watcher.json" in ei.value.detail and "fix.enabled" in ei.value.detail
    assert pool.state == {} and pool.sql == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [{"mode": "fix"}] + [{"mode": "fix", "confirm": v} for v in (False, None, "true", 1)]
)
async def test_fix_without_confirm_true_is_400(pool, on, body) -> None:
    with pytest.raises(HTTPException) as ei:
        await server.post_watcher_mode(body)
    assert ei.value.status_code == 400
    assert pool.state == {} and pool.sql == []


@pytest.mark.asyncio
async def test_fix_with_master_on_and_confirm_is_stored(pool, on) -> None:
    assert await server.post_watcher_mode({"mode": "fix", "confirm": True}) == {"mode": "fix"}
    assert pool.state == {"mode": "fix"}


@pytest.mark.asyncio
async def test_alert_needs_neither_confirm_nor_the_master(pool, off) -> None:
    pool.state["mode"] = "fix"
    assert await server.post_watcher_mode({"mode": "alert"}) == {"mode": "alert"}
    assert pool.state == {"mode": "alert"}


@pytest.mark.asyncio
async def test_alert_works_with_an_unreadable_config(pool, monkeypatch) -> None:
    def boom() -> Any:
        raise ValueError("watcher config unreadable")

    monkeypatch.setattr(server, "_watcher_cfg", boom)
    assert await server.post_watcher_mode({"mode": "alert"}) == {"mode": "alert"}


@pytest.mark.asyncio
async def test_fix_with_an_unreadable_config_is_409(pool, monkeypatch) -> None:
    def boom() -> Any:
        raise ValueError("watcher config unreadable")

    monkeypatch.setattr(server, "_watcher_cfg", boom)
    with pytest.raises(HTTPException) as ei:
        await server.post_watcher_mode({"mode": "fix", "confirm": True})
    assert ei.value.status_code == 409 and pool.sql == []


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"mode": None}, {"mode": "auto"}, {"mode": ["fix"]}])
async def test_unknown_mode_is_422(pool, on, body) -> None:
    with pytest.raises(HTTPException) as ei:
        await server.post_watcher_mode(body)
    assert ei.value.status_code == 422 and pool.sql == []


@pytest.mark.asyncio
async def test_the_master_is_read_from_the_file_at_request_time(pool, monkeypatch, tmp_path):
    path = tmp_path / "watcher.json"
    raw = json.loads(watcher_config.DEFAULT_PATH.read_text(encoding="utf-8"))
    monkeypatch.setattr(server, "_watcher_cfg", lambda: watcher_config.load_watcher_config(path))
    raw["fix"]["enabled"] = False
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(HTTPException) as ei:
        await server.post_watcher_mode({"mode": "fix", "confirm": True})
    assert ei.value.status_code == 409
    raw["fix"]["enabled"] = True
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert await server.post_watcher_mode({"mode": "fix", "confirm": True}) == {"mode": "fix"}


# --- POST /api/watcher/fix_actions/{key} ----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("value", "stored"), [(True, "1"), (False, "0")])
async def test_switch_is_stored(pool, value, stored) -> None:
    out = await server.post_watcher_fix_action("token_check_now", {"on": value})
    assert out == {"key": "token_check_now", "on": value}
    assert pool.state == {"fix_on:token_check_now": stored}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key", ["restart_engine", "orders.no_stop", "", "mode", "recon_now", "candles_now"]
)
async def test_unknown_action_key_is_404(pool, key) -> None:
    with pytest.raises(HTTPException) as ei:
        await server.post_watcher_fix_action(key, {"on": True})
    assert ei.value.status_code == 404 and pool.sql == []


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"on": "true"}, {"on": 1}, {"on": None}])
async def test_switch_body_must_be_a_boolean(pool, body) -> None:
    with pytest.raises(HTTPException) as ei:
        await server.post_watcher_fix_action("token_check_now", body)
    assert ei.value.status_code == 422 and pool.sql == []


# --- writes ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_post_routes_write_only_watcher_state_rows(pool, on) -> None:
    await server.post_watcher_mode({"mode": "fix", "confirm": True})
    await server.post_watcher_fix_action("token_check_now", {"on": True})
    await server.post_watcher_mode({"mode": "alert"})
    assert len(pool.sql) == 3
    assert all(" ".join(s.split()).startswith("INSERT INTO watcher_state ") for s in pool.sql)


@pytest.mark.asyncio
async def test_no_pool_is_503(monkeypatch, on) -> None:
    monkeypatch.setattr(server, "_db_pool", None)
    for resp in (
        await server.post_watcher_mode({"mode": "alert"}),
        await server.post_watcher_fix_action("token_check_now", {"on": True}),
    ):
        assert resp.status_code == 503


@pytest.mark.asyncio
async def test_db_failure_is_503_without_the_connection_string(monkeypatch, on) -> None:
    secret = "postgresql://user:hunter2@host/db"
    monkeypatch.setattr(server, "_db_pool", _Pool(fail=RuntimeError(f"connect failed {secret}")))
    for resp in (
        await server.post_watcher_mode({"mode": "alert"}),
        await server.post_watcher_fix_action("token_check_now", {"on": True}),
    ):
        assert resp.status_code == 503 and "hunter2" not in resp.body.decode()


def test_routes_are_mounted_at_the_agreed_paths(pool, on) -> None:
    client = TestClient(server.app, base_url="http://localhost")  # no lifespan: no real DB
    r = client.post("/api/watcher/mode", json={"mode": "fix"})
    assert r.status_code == 400
    r = client.post("/api/watcher/fix_actions/nope", json={"on": True})
    assert r.status_code == 404 and r.json()["detail"] == "no such fix action"


# --- fix.enabled is file-only ---------------------------------------------------------------

_FIX = {"enabled": False, "max_tries_per_day": 2, "verify_after_s": 120}


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "watcher.json").write_text(json.dumps({"tick_s": 30, "fix": _FIX}), encoding="utf-8")
    (cfg / "sample.json").write_text(json.dumps({"fix": {"enabled": False}}), encoding="utf-8")
    monkeypatch.setattr(server, "_BASE", tmp_path)
    return cfg


@pytest.mark.parametrize(
    "content",
    [
        {"tick_s": 30, "fix": {**_FIX, "enabled": True}},
        {"tick_s": 30, "fix": {**_FIX, "enabled": 0}},  # 0 == False in Python; still a change
        {"tick_s": 30, "fix": {**_FIX, "max_tries_per_day": 99}},
        {"tick_s": 30, "fix": {**_FIX, "extra": 1}},
        {"tick_s": 30, "fix": None},
        {"tick_s": 30},
        {},
    ],
    ids=["flip-enabled", "false-to-zero", "change-tries", "add-key", "null", "remove", "empty"],
)
def test_settings_put_cannot_touch_the_fix_block(config_dir, content) -> None:
    before = (config_dir / "watcher.json").read_bytes()
    with pytest.raises(HTTPException) as ei:
        server.update_setting("watcher", {"content": content})
    assert ei.value.status_code == 403
    assert "fix" in ei.value.detail and "config/watcher.json" in ei.value.detail
    assert (config_dir / "watcher.json").read_bytes() == before
    assert not (config_dir / ".backups").exists()  # refused before anything was written


def test_settings_put_cannot_add_a_fix_block(config_dir) -> None:
    path = config_dir / "watcher.json"
    path.write_text(json.dumps({"tick_s": 30}), encoding="utf-8")
    with pytest.raises(HTTPException) as ei:
        server.update_setting("watcher", {"content": {"tick_s": 30, "fix": {"enabled": True}}})
    assert ei.value.status_code == 403
    assert json.loads(path.read_text(encoding="utf-8")) == {"tick_s": 30}


def test_settings_put_refuses_when_the_file_on_disk_cannot_be_compared(config_dir) -> None:
    path = config_dir / "watcher.json"
    path.write_text("{ not json", encoding="utf-8")
    with pytest.raises(HTTPException) as ei:
        server.update_setting("watcher", {"content": {"fix": {"enabled": True}}})
    assert ei.value.status_code == 403
    assert path.read_text(encoding="utf-8") == "{ not json"


def test_settings_put_of_other_watcher_keys_still_works(config_dir) -> None:
    same_fix_other_order = dict(reversed(list(_FIX.items())))
    new = {"tick_s": 45, "fix": same_fix_other_order}
    assert server.update_setting("watcher", {"content": new}) == {"ok": True}
    assert json.loads((config_dir / "watcher.json").read_text(encoding="utf-8")) == new


def test_settings_put_of_another_file_is_unaffected(config_dir) -> None:
    new = {"fix": {"enabled": True}}
    assert server.update_setting("sample", {"content": new}) == {"ok": True}
    assert json.loads((config_dir / "sample.json").read_text(encoding="utf-8")) == new


@pytest.mark.parametrize("name", ["WATCHER", "Watcher", "watcher.", "./watcher", "x/../watcher"])
def test_settings_put_name_variants_cannot_flip_it(config_dir, name) -> None:
    before = (config_dir / "watcher.json").read_bytes()
    with pytest.raises(HTTPException) as ei:
        server.update_setting(name, {"content": {"fix": {**_FIX, "enabled": True}}})
    assert ei.value.status_code in (403, 404)
    assert (config_dir / "watcher.json").read_bytes() == before


def test_the_guard_does_not_depend_on_the_case_of_the_file_name(config_dir) -> None:
    (config_dir / "watcher.json").rename(config_dir / "Watcher.json")
    with pytest.raises(HTTPException) as ei:
        server.update_setting("Watcher", {"content": {"fix": {**_FIX, "enabled": True}}})
    assert ei.value.status_code == 403


def test_the_shared_writer_itself_refuses(config_dir) -> None:
    """Every file write in server.py goes through it, so another route cannot get round the rule."""
    with pytest.raises(HTTPException) as ei:
        server._write_json_atomic(config_dir / "watcher.json", {"fix": {"enabled": True}})
    assert ei.value.status_code == 403


def test_settings_put_over_http_is_403(config_dir) -> None:
    client = TestClient(server.app, base_url="http://localhost")
    body = {"content": {"tick_s": 30, "fix": {**_FIX, "enabled": True}}}
    r = client.put("/api/settings/watcher", json=body)
    assert r.status_code == 403
    on_disk = json.loads((config_dir / "watcher.json").read_text(encoding="utf-8"))
    assert on_disk["fix"]["enabled"] is False


# --- mode shown while the master is off -----------------------------------------------------


@pytest.mark.asyncio
async def test_status_reports_alert_while_the_master_is_off_whatever_is_stored(pool, off) -> None:
    pool.state.update({"mode": "fix", "fix_on:token_check_now": "1"})
    out = await server.get_watcher_status()
    assert out["mode"] == "alert" and out["fix"]["master"] is False
    assert pool.state["mode"] == "fix"  # reported only; the status read resets nothing
