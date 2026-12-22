"""Launcher: Telegram retry for a PC that just woke, and the resume handler."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import launcher


def test_retry_keeps_trying_until_the_network_is_back() -> None:
    sent = iter([False, False, True])
    sleeps: list[float] = []
    with (
        patch.object(launcher, "_telegram_creds", return_value=("t", "c")),
        patch.object(launcher, "_push_alert", side_effect=lambda *_: next(sent)) as push,
    ):
        ok = launcher._push_alert_retry("x", MagicMock(), tries=5, delay_s=15.0, sleep=sleeps.append)
    assert ok and push.call_count == 3 and sleeps == [15.0, 15.0]


def test_retry_gives_up_after_the_cap() -> None:
    with (
        patch.object(launcher, "_telegram_creds", return_value=("t", "c")),
        patch.object(launcher, "_push_alert", return_value=False) as push,
    ):
        ok = launcher._push_alert_retry("x", MagicMock(), tries=3, delay_s=0.0, sleep=lambda _s: None)
    assert ok is False and push.call_count == 3


def test_retry_does_not_loop_when_telegram_is_not_configured() -> None:
    with (
        patch.object(launcher, "_telegram_creds", return_value=("", "")),
        patch.object(launcher, "_push_alert", return_value=False) as push,
    ):
        ok = launcher._push_alert_retry("x", MagicMock(), tries=40, sleep=lambda _s: None)
    assert ok is False and push.call_count == 1


def test_handle_resume_logs_records_and_alerts_without_blocking(tmp_path) -> None:
    log = MagicMock()
    with (
        patch.object(launcher, "ROOT", tmp_path),
        patch.object(launcher.threading, "Thread") as thread,
    ):
        (tmp_path / "logs").mkdir()
        launcher._handle_resume(3 * 3600.0, log)
    assert log.error.call_args.args[0] == "system_resume_detected"
    assert (tmp_path / "logs" / "last_resume.json").exists()
    thread.return_value.start.assert_called_once()
    assert "asleep" in thread.call_args.kwargs["args"][0]


def test_handle_resume_never_raises() -> None:
    with patch("src.infrastructure.sleep_guard.market_minutes_missed", side_effect=OSError("x")):
        launcher._handle_resume(600.0, MagicMock())
