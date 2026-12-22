"""Sleep guard: keep-awake request, resume gap, market minutes lost, resume event file."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from src.infrastructure import sleep_guard as sg

IST = ZoneInfo("Asia/Kolkata")
MON = datetime(2031, 3, 10, 6, 48, tzinfo=IST)  # a Monday


def test_resume_gap_only_for_a_real_freeze() -> None:
    assert sg.resume_gap_s(100.0, 102.1) is None  # ordinary 2 s loop
    assert sg.resume_gap_s(100.0, 100.0 + 3 * 3600) == 3 * 3600
    assert sg.resume_gap_s(100.0, 40.0) is None  # clock stepped backwards


def test_market_minutes_counts_only_session_time_on_trading_days() -> None:
    # asleep 06:48 -> 09:51 on a Monday: only 09:15..09:51 is market time
    assert sg.market_minutes_missed(MON, MON.replace(hour=9, minute=51)) == 36
    # a Sunday has no market
    sun = datetime(2031, 3, 9, 6, 0, tzinfo=IST)
    assert sg.market_minutes_missed(sun, sun.replace(hour=20)) == 0
    # overnight Mon 20:00 -> Tue 10:00 only counts Tuesday 09:15..10:00
    mon_eve = MON.replace(hour=20, minute=0)
    assert sg.market_minutes_missed(mon_eve, mon_eve + timedelta(hours=14)) == 45


def test_message_says_how_long_and_whether_market_time_was_lost() -> None:
    end = MON.replace(hour=9, minute=51)
    text = sg.resume_message(MON, end, 36)
    assert "asleep" in text and "183 min" in text and "36 min" in text and "11.4" in text
    assert "None of it was market hours" in sg.resume_message(MON, end, 0)


def test_resume_event_is_read_only_while_fresh(tmp_path) -> None:
    end = MON.replace(hour=9, minute=51)
    sg.write_resume_event(tmp_path, MON, end, 36)
    assert "asleep" in (sg.read_recent_resume_event(tmp_path, now=end + timedelta(minutes=2)) or "")
    assert sg.read_recent_resume_event(tmp_path, now=end + timedelta(hours=2)) is None
    assert sg.read_recent_resume_event(tmp_path / "nope", now=end) is None


def test_keep_awake_is_a_noop_off_windows(monkeypatch) -> None:
    monkeypatch.setattr(sg.sys, "platform", "linux")
    assert sg.keep_system_awake() is None


def test_keep_awake_sets_then_clears_the_execution_state(monkeypatch) -> None:
    import ctypes

    calls: list[int] = []
    kernel = SimpleNamespace(SetThreadExecutionState=lambda flags: calls.append(flags) or 0x80000000)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    monkeypatch.setattr(sg.sys, "platform", "win32")
    stop = threading.Event()
    t = sg.keep_system_awake(stop)
    assert t is not None and t.daemon
    assert calls == [sg.ES_CONTINUOUS | sg.ES_SYSTEM_REQUIRED]
    stop.set()
    t.join(timeout=2)
    assert calls[-1] == sg.ES_CONTINUOUS  # request dropped when the guard stops


def test_keep_awake_reports_failure_instead_of_claiming_success(monkeypatch) -> None:
    import ctypes

    kernel = SimpleNamespace(SetThreadExecutionState=lambda flags: 0)  # 0 = the call failed
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    monkeypatch.setattr(sg.sys, "platform", "win32")
    assert sg.keep_system_awake(threading.Event()) is None


@pytest.mark.parametrize("raw", ["not json", "{}"])
def test_unreadable_event_file_is_ignored(tmp_path, raw) -> None:
    (tmp_path / sg.EVENT_FILE_NAME).write_text(raw, encoding="utf-8")
    assert sg.read_recent_resume_event(tmp_path) is None
