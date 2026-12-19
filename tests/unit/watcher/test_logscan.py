"""LogScanner: incremental, read-only reader of the engine's daily log. Fake log lines only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.watcher.logscan import LogScanner, signature_of

IST = timezone(timedelta(hours=5, minutes=30))
DAY = datetime(2031, 3, 10, 10, 0, 0, tzinfo=IST)
ERR = frozenset({"ERROR", "CRITICAL"})


class FakeState:
    def __init__(self, data: dict[str, str] | None = None) -> None:
        self.data: dict[str, str] = dict(data or {})

    async def get_state(self, key: str) -> str | None:
        return self.data.get(key)

    async def set_state(self, key: str, value: str) -> None:
        self.data[key] = value


def line(ts: datetime, level: str, comp: str, msg: str) -> str:
    return (
        f"{ts:%d-%m-%Y %H:%M:%S}.{ts.microsecond // 1000:03d} | {level:<8} | {comp:<20} | {msg}\n"
    )


def log_path(d: Path, when: datetime) -> Path:
    return d / f"trading-{when:%Y-%m-%d}.log"


def append(path: Path, text: str) -> None:
    with path.open("ab") as fh:
        fh.write(text.encode("utf-8"))


async def test_two_scans_return_each_event_once(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    append(p, line(DAY - timedelta(minutes=5), "ERROR", "fakecomp", "boom one"))
    sc = LogScanner(tmp_path, FakeState())
    await sc.scan(DAY)
    assert [e.text for e in sc.window(30)] == ["boom one"]
    append(p, line(DAY + timedelta(seconds=5), "ERROR", "fakecomp", "boom two"))
    await sc.scan(DAY + timedelta(seconds=30))
    assert [e.text for e in sc.window(30)] == ["boom one", "boom two"]
    await sc.scan(DAY + timedelta(seconds=60))
    assert len(sc.window(30)) == 2


async def test_scan_is_rate_limited(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    append(p, line(DAY, "ERROR", "fakecomp", "one"))
    sc = LogScanner(tmp_path, FakeState())
    await sc.scan(DAY)
    append(p, line(DAY, "ERROR", "fakecomp", "two"))
    await sc.scan(DAY + timedelta(seconds=5))
    assert len(sc.window(30)) == 1
    await sc.scan(DAY + timedelta(seconds=21))
    assert len(sc.window(30)) == 2


async def test_half_written_last_line_waits(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    full = line(DAY, "ERROR", "fakecomp", "complete event")
    partial = line(DAY, "ERROR", "fakecomp", "split event")
    append(p, full + partial[:40])
    sc = LogScanner(tmp_path, FakeState())
    await sc.scan(DAY)
    assert [e.text for e in sc.window(30)] == ["complete event"]
    append(p, partial[40:])
    await sc.scan(DAY + timedelta(seconds=30))
    assert [e.text for e in sc.window(30)] == ["complete event", "split event"]


async def test_new_day_file_picked_up_and_old_offset_dropped(tmp_path: Path) -> None:
    p1 = log_path(tmp_path, DAY)
    append(p1, line(DAY, "ERROR", "fakecomp", "day one error"))
    state = FakeState()
    sc = LogScanner(tmp_path, state)
    await sc.scan(DAY)
    assert state.data["logscan:file"] == p1.name
    assert int(state.data["logscan:offset"]) == p1.stat().st_size

    nxt = datetime(2031, 3, 11, 0, 5, 0, tzinfo=IST)
    p2 = log_path(tmp_path, nxt)
    append(p2, line(nxt, "ERROR", "fakecomp", "day two error"))
    await sc.scan(nxt)
    assert "day two error" in [e.text for e in sc.window(30)]
    assert state.data["logscan:file"] == p2.name
    assert int(state.data["logscan:offset"]) == p2.stat().st_size


async def test_file_smaller_than_offset_restarts_from_zero(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    append(p, line(DAY, "ERROR", "fakecomp", "after rotation"))
    state = FakeState({"logscan:file": p.name, "logscan:offset": "999999"})
    sc = LogScanner(tmp_path, state)
    await sc.scan(DAY)
    assert [e.text for e in sc.window(30)] == ["after rotation"]
    assert int(state.data["logscan:offset"]) == p.stat().st_size


async def test_stored_offset_resumes_without_rereading(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    old = line(DAY, "ERROR", "fakecomp", "already seen")
    append(p, old)
    state = FakeState({"logscan:file": p.name, "logscan:offset": str(len(old.encode()))})
    append(p, line(DAY, "ERROR", "fakecomp", "fresh"))
    sc = LogScanner(tmp_path, state)
    await sc.scan(DAY)
    assert [e.text for e in sc.window(30)] == ["fresh"]


async def test_missing_file_gives_empty_window(tmp_path: Path) -> None:
    sc = LogScanner(tmp_path, FakeState())
    await sc.scan(DAY)
    assert sc.window(30) == []


async def test_unreadable_file_raises_on_every_call_not_only_the_first(
    tmp_path: Path, monkeypatch
) -> None:
    """A today's file that cannot be read is not "no errors": the failure reaches every caller."""
    import pytest
    from src.watcher import logscan

    append(log_path(tmp_path, DAY), line(DAY, "ERROR", "fakecomp", "boom"))

    def deny(*a, **k):
        raise PermissionError("fake: access denied")

    monkeypatch.setattr(logscan, "_read_chunk", deny)
    sc = LogScanner(tmp_path, FakeState())
    with pytest.raises(PermissionError):
        await sc.scan(DAY)
    with pytest.raises(PermissionError):  # the 20 s guard must not hide it from the next check
        await sc.scan(DAY + timedelta(seconds=1))


async def test_stat_failure_other_than_missing_raises(tmp_path: Path, monkeypatch) -> None:
    import pytest

    def deny(self, *a, **k):
        raise PermissionError("fake: access denied")

    monkeypatch.setattr(Path, "stat", deny)
    with pytest.raises(PermissionError):
        await LogScanner(tmp_path, FakeState()).scan(DAY)


async def test_first_scan_reads_only_the_tail(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    width = 100
    n = 100_000
    with p.open("wb") as fh:
        for i in range(n):
            body = f"evt{i:06d}".ljust(width - 60, "x")
            fh.write(line(DAY - timedelta(minutes=1), "ERROR", "fakecomp", body).encode())
    size = p.stat().st_size
    assert size >= 10_000_000
    state = FakeState()
    sc = LogScanner(tmp_path, state, first_scan_tail_bytes=2_000_000)
    await sc.scan(DAY)
    evs = sc.window(30)
    assert 0 < len(evs) < n // 2
    first = int(evs[0].text[3:9])
    assert first >= n - (2_000_000 // (size // n)) - 1  # nothing older than the tail
    assert int(evs[-1].text[3:9]) == n - 1
    assert int(state.data["logscan:offset"]) == size


async def test_stdout_traceback_is_one_event_with_final_line_signature(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    t = DAY - timedelta(minutes=1)
    lines = ["Traceback (most recent call last):"]
    for i in range(10):
        lines.append(f'  File "C:\\fake\\dir\\mod{i}.py", line {10 + i}, in fn{i}')
    lines.append("fakepkg.FakeError: bad thing 42 happened")
    assert len(lines) == 12
    append(p, line(t, "INFO", "fakecomp", "before"))
    append(p, "".join(line(t, "ERROR", "api_stdout", m) for m in lines))
    append(p, line(t + timedelta(seconds=1), "INFO", "fakecomp", "after"))
    sc = LogScanner(tmp_path, FakeState())
    await sc.scan(DAY)
    evs = sc.window(30)
    assert len(evs) == 1
    assert evs[0].component == "api_stdout"
    assert evs[0].signature == signature_of(
        "api_stdout", "fakepkg.FakeError: bad thing 42 happened"
    )
    assert "Traceback (most recent call last):" in evs[0].text


async def test_traceback_at_end_of_file_still_visible_and_not_duplicated(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    t = DAY - timedelta(minutes=1)
    append(p, line(t, "ERROR", "api_stdout", "Traceback (most recent call last):"))
    append(p, line(t, "ERROR", "api_stdout", "fakepkg.FakeError: x"))
    sc = LogScanner(tmp_path, FakeState())
    await sc.scan(DAY)
    assert len(sc.window(30)) == 1
    append(p, line(t, "ERROR", "api_stdout", "Traceback (most recent call last):"))
    append(p, line(t, "ERROR", "api_stdout", "fakepkg.OtherError: y"))
    await sc.scan(DAY + timedelta(seconds=30))
    sigs = [e.signature for e in sc.window(30)]
    assert len(sigs) == 2 and sigs[0] != sigs[1]


async def test_window_can_leave_out_the_traceback_still_being_written(tmp_path: Path) -> None:
    t = DAY - timedelta(minutes=1)
    append(
        log_path(tmp_path, DAY),
        line(t, "ERROR", "api_stdout", "Traceback (most recent call last):"),
    )
    sc = LogScanner(tmp_path, FakeState())
    await sc.scan(DAY)
    assert len(sc.window(30)) == 1
    assert sc.window(30, include_pending=False) == []


async def test_unmatched_line_continues_only_stdout_events(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    t = DAY - timedelta(minutes=1)
    append(p, line(t, "ERROR", "fakecomp", "plain error"))
    append(p, "stray continuation line\n")
    append(p, line(t, "ERROR", "api_stdout", "stdout error"))
    append(p, "second physical line\n")
    sc = LogScanner(tmp_path, FakeState())
    await sc.scan(DAY)
    evs = sc.window(30)
    assert [e.component for e in evs] == ["fakecomp", "api_stdout"]
    assert "stray" not in evs[0].text
    assert "second physical line" in evs[1].text


async def test_default_window_excludes_info_and_warning(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    t = DAY - timedelta(minutes=1)
    for lvl in ("INFO", "WARNING", "DEBUG", "SUCCESS", "ERROR", "CRITICAL"):
        append(p, line(t, lvl, "fakecomp", f"{lvl} line"))
    sc = LogScanner(tmp_path, FakeState())
    await sc.scan(DAY)
    assert [e.level for e in sc.window(30)] == ["ERROR", "CRITICAL"]
    assert [e.level for e in sc.window(30, frozenset({"WARNING"}))] == ["WARNING"]


async def test_window_filters_by_age(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    append(p, line(DAY - timedelta(minutes=20), "ERROR", "fakecomp", "older"))
    append(p, line(DAY - timedelta(minutes=2), "ERROR", "fakecomp", "recent"))
    sc = LogScanner(tmp_path, FakeState())
    await sc.scan(DAY)
    assert [e.text for e in sc.window(5)] == ["recent"]
    assert [e.text for e in sc.window(30)] == ["older", "recent"]


def test_signature_normalises_variable_parts() -> None:
    a = signature_of(
        "fakecomp", "order 123 failed for 'TRD-ABC123' at C:\\fake\\x.py addr 0xdeadbeef"
    )
    b = signature_of(
        "fakecomp", "order 987 failed for 'TRD-XYZ999' at D:\\other\\y.py addr 0x1234abcd"
    )
    assert a == b
    assert "123" not in a
    assert signature_of("fakecomp", "a" * 500).__len__() <= 160
    assert signature_of("compa", "same text") != signature_of("compb", "same text")


def _write_big(p: Path, n: int, level: str = "ERROR") -> int:
    with p.open("wb") as fh:
        for i in range(n):
            body = f"evt{i:06d}".ljust(40, "x")
            fh.write(line(DAY - timedelta(minutes=1), level, "fakecomp", body).encode())
    return p.stat().st_size


async def test_restart_with_yesterdays_state_reads_only_the_tail(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    size = _write_big(p, 100_000)
    assert size >= 10_000_000
    state = FakeState({"logscan:file": "trading-2031-03-09.log", "logscan:offset": "12345"})
    sc = LogScanner(tmp_path, state, first_scan_tail_bytes=2_000_000)
    await sc.scan(DAY)
    evs = sc.window(30)
    assert 0 < len(evs) < 100_000 // 2
    assert int(evs[0].text[3:9]) > 100_000 // 2
    assert int(state.data["logscan:offset"]) == size


async def test_restart_with_far_behind_same_day_offset_clamps_to_tail(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    size = _write_big(p, 100_000)
    state = FakeState({"logscan:file": p.name, "logscan:offset": "0"})
    sc = LogScanner(tmp_path, state, first_scan_tail_bytes=2_000_000)
    await sc.scan(DAY)
    evs = sc.window(30)
    assert 0 < len(evs) < 100_000 // 2
    assert int(state.data["logscan:offset"]) == size


async def test_backlog_bigger_than_cap_is_consumed_over_scans_exactly_once(tmp_path: Path) -> None:
    p = log_path(tmp_path, DAY)
    n = 3000
    _write_big(p, n)
    # first scan starts at 0 because the stored offset is within the tail allowance
    state = FakeState({"logscan:file": p.name, "logscan:offset": "0"})
    sc = LogScanner(tmp_path, state, max_bytes_per_scan=100_000, first_scan_tail_bytes=10_000_000)
    for k in range(10):
        await sc.scan(DAY + timedelta(seconds=30 * k))
    ids = [int(e.text[3:9]) for e in sc.window(30)]
    assert ids == list(range(n))


def test_signature_keeps_apostrophe_prose_distinct_but_normalises_quoted_ids() -> None:
    a = signature_of("fakecomp", "Couldn't fetch 3 rows for user's account")
    b = signature_of("fakecomp", "Couldn't fetch 3 rows for admin's account")
    assert a != b
    assert "user" in a and "admin" in b
    assert signature_of("fakecomp", "bad id 'abc123def' seen") == signature_of(
        "fakecomp", "bad id 'zzz999yyy' seen"
    )
    assert "'ID'" in signature_of("fakecomp", "bad id 'abc123def' seen")
