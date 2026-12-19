"""Watcher config loader: strict about required keys, ships disabled."""

from __future__ import annotations

import json

import pytest
from src.watcher.config import ROOT, load_watcher_config


def _good() -> dict:
    return json.loads((ROOT / "config/watcher.json").read_text(encoding="utf-8"))


def test_shipped_config_loads_and_is_enabled_in_alert_only_mode() -> None:
    cfg = load_watcher_config()
    assert cfg.enabled is True
    assert cfg.fix.enabled is False  # Fix mode stays file-gated and off
    assert cfg.tick_s == 30
    assert cfg.check_timeout_s == 20
    assert cfg.clear_after_runs == 2
    assert cfg.heartbeat_dead_s == 90
    assert cfg.notify["p3_digest_hhmm"] == "15:50"
    assert "orders.unfilled" in cfg.checks
    assert len(cfg.loops) == 14  # the loops that tick, incl. _fix_request_loop


@pytest.mark.parametrize(
    "key",
    [
        "enabled",
        "tick_s",
        "check_timeout_s",
        "clear_after_runs",
        "heartbeat_dead_s",
        "notify",
        "checks",
        "loops",
    ],
)
def test_config_rejects_missing_keys(tmp_path, key) -> None:
    raw = _good()
    del raw[key]
    p = tmp_path / "watcher.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match=key):
        load_watcher_config(p)


def test_config_rejects_bad_types(tmp_path) -> None:
    raw = _good()
    raw["tick_s"] = 0
    p = tmp_path / "watcher.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="tick_s"):
        load_watcher_config(p)


def test_config_rejects_a_bad_notify_block(tmp_path) -> None:
    raw = _good()
    raw["notify"]["alive_hhmm"] = "25:99"
    p = tmp_path / "watcher.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="notify"):
        load_watcher_config(p)
    raw = _good()
    raw["notify"] = {}
    p.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="notify"):
        load_watcher_config(p)


def test_main_exits_2_on_a_bad_notify_block(tmp_path) -> None:
    from src.watcher.__main__ import main

    raw = _good()
    raw["notify"]["p2_batch_minutes"] = "soon"
    p = tmp_path / "watcher.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    assert main(["--config", str(p)]) == 2
