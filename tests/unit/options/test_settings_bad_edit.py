"""A bad save of options_settings.json must not stop the loop that runs live stops
."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from src.options import seller_settings

from tests.unit.options.test_desk_broker_executors import _capture_alerts

_NAME = "options_intraday_short_premium2"


def test_bad_edit_keeps_the_last_good_block_and_alerts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alerts = _capture_alerts(monkeypatch)
    path = tmp_path / "options_settings.json"
    monkeypatch.setattr(seller_settings, "_SETTINGS_PATH", path)
    monkeypatch.setattr(seller_settings, "_short_premium_cache", {})
    path.write_text(json.dumps({"options_trading": {_NAME: {"sl_pct": 30}}}), encoding="utf-8")
    assert seller_settings.short_premium2() == {"sl_pct": 30}

    path.write_text('{"options_trading": {,}', encoding="utf-8")
    stamp = path.stat().st_mtime + 10
    os.utime(path, (stamp, stamp))

    assert seller_settings.short_premium2() == {"sl_pct": 30}
    assert alerts
