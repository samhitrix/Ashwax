"""Watcher tests call the real ``main()``, which would set up logging into the live ``logs/`` folder.
A test that feeds it a bad config then writes a genuine-looking ``watcher_config_invalid`` error into the
log the running watcher reads, and it raises a false incident (seen once)."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_live_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.watcher.__main__.setup_logging", lambda *a, **k: None)
