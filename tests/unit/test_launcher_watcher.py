"""Launcher: the watcher is a non-core process. Nothing about it may stop, delay or crash the stack."""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

import launcher
import pytest


class _Log:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def _add(self, level: str, msg: str) -> None:
        self.lines.append((level, msg))

    def info(self, msg: str, *a: Any, **k: Any) -> None:
        self._add("INFO", msg)

    def warning(self, msg: str, *a: Any, **k: Any) -> None:
        self._add("WARNING", msg)

    def error(self, msg: str, *a: Any, **k: Any) -> None:
        self._add("ERROR", msg)

    def success(self, msg: str, *a: Any, **k: Any) -> None:
        self._add("INFO", msg)

    def debug(self, msg: str, *a: Any, **k: Any) -> None:
        self._add("DEBUG", msg)

    def msgs(self, level: str | None = None) -> list[str]:
        return [m for lv, m in self.lines if level is None or lv == level]


class _Proc:
    """Stand-in for subprocess.Popen: alive until `exit(code)` or `kill()`."""

    _next_pid = 1000

    def __init__(self, cmd: Any = None, code: int | None = None) -> None:
        _Proc._next_pid += 1
        self.pid = _Proc._next_pid
        self.cmd = cmd
        self.stdout = None
        self.returncode = code
        self.calls: list[str] = []

    def poll(self) -> int | None:
        return self.returncode

    def exit(self, code: int) -> None:
        self.returncode = code

    def send_signal(self, _sig: Any) -> None:
        self.calls.append("signal")

    def terminate(self) -> None:
        self.calls.append("signal")

    def kill(self) -> None:
        self.calls.append("kill")
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int | None:
        return self.returncode


class _HostileProc(_Proc):
    """A watcher whose every method raises (e.g. PermissionError on signal)."""

    def poll(self) -> int | None:
        raise PermissionError("poll denied")

    def send_signal(self, _sig: Any) -> None:
        raise PermissionError("signal denied")

    def terminate(self) -> None:
        raise PermissionError("terminate denied")

    def kill(self) -> None:
        raise PermissionError("kill denied")


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


# ── _watcher_enabled ────────────────────────────────────────────────────────────


def test_watcher_cmd() -> None:
    assert [launcher.sys.executable, "-m", "src.watcher"] == launcher.WATCHER_CMD


def test_watcher_disabled_not_spawned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _write(tmp_path / "watcher.json", json.dumps({"enabled": False}))
    assert launcher._watcher_enabled(cfg) is False
    spawned: list[Any] = []
    monkeypatch.setattr(launcher, "_watcher_enabled", lambda *_a: False)
    monkeypatch.setattr(launcher, "_spawn_watcher", lambda *_a: spawned.append(1))
    log = _Log()
    sup = launcher._WatcherSupervisor([], log)  # type: ignore[arg-type]
    sup.start(0.0)
    sup.poll(1000.0)
    assert spawned == []
    assert sup.proc is None
    assert len(log.lines) <= 1  # at most one info line when switched off


def test_watcher_enabled_true_only_for_literal_true(tmp_path: Path) -> None:
    assert launcher._watcher_enabled(_write(tmp_path / "a.json", '{"enabled": true}')) is True
    assert launcher._watcher_enabled(_write(tmp_path / "b.json", '{"enabled": "true"}')) is False
    assert launcher._watcher_enabled(_write(tmp_path / "c.json", '{"enabled": 1}')) is False
    assert launcher._watcher_enabled(_write(tmp_path / "d.json", "{}")) is False


def test_unreadable_watcher_config_is_disabled(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken = _write(tmp_path / "w.json", "{not json")
    with caplog.at_level(logging.WARNING):
        assert launcher._watcher_enabled(broken) is False
        assert launcher._watcher_enabled(tmp_path / "missing.json") is False
        assert launcher._watcher_enabled(_write(tmp_path / "list.json", "[1]")) is False
    assert sum("watcher_config_unreadable" in r.getMessage() for r in caplog.records) == 3


# ── _watcher_may_restart ─────────────────────────────────────────────────────────


def test_watcher_restart_limit() -> None:
    now = 10_000.0
    assert launcher._watcher_may_restart([], now) is True
    assert launcher._watcher_may_restart([now - 10] * 4, now) is True
    assert launcher._watcher_may_restart([now - 10] * 5, now) is False
    # restarts older than the 1 h window no longer count
    assert launcher._watcher_may_restart([now - 3700] * 5 + [now - 5], now) is True


# ── supervisor ───────────────────────────────────────────────────────────────────


@pytest.fixture
def sup_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    env: dict[str, Any] = {"spawned": [], "alerts": [], "fail_spawn": False}

    def _spawn(threads: Any, log: Any) -> _Proc:
        if env["fail_spawn"]:
            raise OSError("cannot start")
        p = _Proc(launcher.WATCHER_CMD)
        env["spawned"].append(p)
        return p

    monkeypatch.setattr(launcher, "_watcher_enabled", lambda *_a: True)
    monkeypatch.setattr(launcher, "_spawn_watcher", _spawn)
    monkeypatch.setattr(launcher, "_push_alert_async", lambda text, log: env["alerts"].append(text))
    return env


def _sup() -> tuple[Any, _Log]:
    log = _Log()
    return launcher._WatcherSupervisor([], log), log  # type: ignore[arg-type]


def test_watcher_exit_does_not_stop_stack(sup_env: dict[str, Any]) -> None:
    """The supervisor never touches `procs`, so the core_process_down check cannot see the watcher."""
    sup, log = _sup()
    procs: list[Any] = [_Proc(), _Proc()]
    sup.start(0.0)
    sup.proc.exit(1)  # type: ignore[union-attr]
    sup.poll(1.0)
    sup.poll(1.0 + launcher._WATCHER_RESTART_DELAY_S)
    assert len(sup_env["spawned"]) == 2
    assert sup.proc is sup_env["spawned"][1]
    assert sup.proc not in procs
    assert all(p.poll() is None for p in procs)
    assert "watcher_restarted" in log.msgs()


def test_exit_code_0_means_off_no_restart_no_alert(sup_env: dict[str, Any]) -> None:
    sup, log = _sup()
    sup.start(0.0)
    sup.proc.exit(0)  # type: ignore[union-attr]
    for t in (1.0, 100.0, 5000.0):
        sup.poll(t)
    assert len(sup_env["spawned"]) == 1
    assert sup_env["alerts"] == []
    assert "watcher_exited_off" in log.msgs()


def test_exit_code_2_alerts_once_no_restart(sup_env: dict[str, Any]) -> None:
    sup, log = _sup()
    sup.start(0.0)
    sup.proc.exit(2)  # type: ignore[union-attr]
    for t in (1.0, 100.0, 5000.0):
        sup.poll(t)
    assert len(sup_env["spawned"]) == 1
    assert len(sup_env["alerts"]) == 1
    assert "config" in sup_env["alerts"][0].lower()


def test_restart_waits_for_the_delay(sup_env: dict[str, Any]) -> None:
    sup, _log = _sup()
    sup.start(0.0)
    sup.proc.exit(1)  # type: ignore[union-attr]
    sup.poll(10.0)  # exit seen at t=10
    sup.poll(10.0 + launcher._WATCHER_RESTART_DELAY_S - 1)
    assert len(sup_env["spawned"]) == 1  # still waiting
    sup.poll(10.0 + launcher._WATCHER_RESTART_DELAY_S)
    assert len(sup_env["spawned"]) == 2


def test_sixth_crash_in_window_alerts_once_and_stops_restarting(sup_env: dict[str, Any]) -> None:
    sup, _log = _sup()
    d = launcher._WATCHER_RESTART_DELAY_S
    t = 0.0
    sup.start(t)
    for _ in range(5):  # five crashes -> five restarts
        sup.proc.exit(1)  # type: ignore[union-attr]
        t += 1
        sup.poll(t)
        t += d
        sup.poll(t)
    assert len(sup_env["spawned"]) == 6
    assert sup_env["alerts"] == []
    sup.proc.exit(1)  # type: ignore[union-attr]
    for _ in range(4):  # sixth crash: no more restarts, one alert
        t += d
        sup.poll(t)
    assert len(sup_env["spawned"]) == 6
    assert sup_env["alerts"] == [
        "ASHWAX: watcher crashed 5x in 1h and was not restarted. Trading continues unwatched."
    ]


def test_spawn_failure_is_a_failed_start_with_the_same_limit(sup_env: dict[str, Any]) -> None:
    sup_env["fail_spawn"] = True
    sup, log = _sup()
    d = launcher._WATCHER_RESTART_DELAY_S
    sup.start(0.0)  # must not raise
    assert sup.proc is None
    t = 0.0
    for _ in range(10):
        t += d
        sup.poll(t)  # must not raise
    assert sup_env["spawned"] == []
    assert len(sup_env["alerts"]) == 1
    assert "watcher_start_failed" in log.msgs("ERROR")


def test_poll_swallows_any_exception(sup_env: dict[str, Any]) -> None:
    class _Bad(_Proc):
        def poll(self) -> int | None:
            raise RuntimeError("boom")

    sup, log = _sup()
    sup.proc = _Bad()
    sup.poll(1.0)  # must not raise
    assert "watcher_supervisor_error" in log.msgs("ERROR")
    n = len(log.lines)
    sup.poll(2.0)  # backed off: no log spam every loop
    assert len(log.lines) == n


def test_alert_failure_cannot_escape(
    sup_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(text: str, log: Any) -> None:
        raise RuntimeError("telegram down")

    monkeypatch.setattr(launcher, "_push_alert_async", _boom)
    sup, _log = _sup()
    sup.start(0.0)
    sup.proc.exit(2)  # type: ignore[union-attr]
    sup.poll(1.0)  # must not raise


# ── R4: the alert never blocks the main loop ─────────────────────────────────────


def test_push_alert_async_returns_while_the_push_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    seen: list[str] = []

    def _slow(text: str, log: Any) -> bool:
        seen.append(text)
        release.wait(5)
        return True

    monkeypatch.setattr(launcher, "_push_alert", _slow)
    t0 = time.monotonic()
    th = launcher._push_alert_async("hello", _Log())  # type: ignore[arg-type]
    assert time.monotonic() - t0 < 1.0
    assert th is not None and th.daemon
    release.set()
    th.join(5)
    assert seen == ["hello"]


# ── main(): the real loop and shutdown path ──────────────────────────────────────


class _Main:
    """Runs launcher.main() with fake processes. Iterations = number of loop sleeps allowed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, iterations: int = 6) -> None:
        self.log = _Log()
        self.procs: dict[str, list[_Proc]] = {}
        self.iterations = iterations
        self.sleeps = 0
        self.watcher_popen_raises = False
        self.watcher_hostile = False
        self.on_sleep: Any = None
        mp = monkeypatch
        mp.setattr(launcher, "setup_logging", lambda *_a, **_k: None)
        mp.setattr(launcher, "get_logger", lambda *_a, **_k: self.log)
        mp.setattr(launcher, "_kill_stale_processes", lambda *_a: None)
        mp.setattr(launcher, "_free_port", lambda *_a: None)
        mp.setattr(launcher, "_safe_boot_broker_logins", lambda *_a: {})
        mp.setattr(launcher, "_probe_port", lambda *_a, **_k: True)
        mp.setattr(launcher, "_heartbeat_age", lambda: 1.0)
        mp.setattr(launcher, "_WATCHER_RESTART_DELAY_S", 0.0)
        mp.setattr(launcher.subprocess, "Popen", self._popen)
        mp.setattr(launcher.time, "sleep", self._sleep)

    def kind(self, cmd: Any) -> str:
        if cmd == launcher.WATCHER_CMD:
            return "watcher"
        if cmd == launcher.API_CMD:
            return "api"
        if cmd == launcher.ORCHESTRATOR_CMD:
            return "orch"
        return "dash"

    def _popen(self, cmd: Any, **_kw: Any) -> _Proc:
        kind = self.kind(cmd)
        if kind == "watcher" and self.watcher_popen_raises:
            raise OSError("spawn failed")
        p = _HostileProc(cmd) if kind == "watcher" and self.watcher_hostile else _Proc(cmd)
        self.procs.setdefault(kind, []).append(p)
        return p

    def _sleep(self, *_a: Any) -> None:
        self.sleeps += 1
        if self.on_sleep:
            self.on_sleep(self)
        if self.sleeps == self.iterations + 1:  # once: the shutdown path sleeps too
            raise KeyboardInterrupt

    def run(self) -> None:
        launcher.main()


def test_main_disabled_never_spawns_watcher(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "_watcher_enabled", lambda *_a: False)
    m = _Main(monkeypatch)
    m.run()
    assert "watcher" not in m.procs
    assert {"api", "orch", "dash"} <= set(m.procs)
    assert "core_process_down_stopping" not in m.log.msgs()


def test_main_watcher_death_restarts_it_and_never_stops_the_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(launcher, "_watcher_enabled", lambda *_a: True)
    m = _Main(monkeypatch)

    def _kill_first_watcher(mm: _Main) -> None:
        if mm.sleeps == 2:
            mm.procs["watcher"][0].exit(1)

    m.on_sleep = _kill_first_watcher
    m.run()
    assert len(m.procs["watcher"]) >= 2
    assert "watcher_restarted" in m.log.msgs()
    assert "core_process_down_stopping" not in m.log.msgs()
    # ran to the interrupt: the other processes were alive until shutdown, then stopped normally
    for kind in ("api", "orch", "dash"):
        assert m.procs[kind][0].calls == ["signal", "kill"]


def test_main_watcher_popen_failure_does_not_stop_the_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(launcher, "_watcher_enabled", lambda *_a: True)
    monkeypatch.setattr(launcher, "_push_alert_async", lambda *_a: None)
    m = _Main(monkeypatch, iterations=8)
    m.watcher_popen_raises = True
    m.run()
    assert "watcher" not in m.procs
    assert "core_process_down_stopping" not in m.log.msgs()
    assert "watcher_start_failed" in m.log.msgs("ERROR")
    assert m.sleeps > 8  # the loop kept running until the test interrupted it


def test_main_stops_the_watcher_on_keyboard_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "_watcher_enabled", lambda *_a: True)
    m = _Main(monkeypatch)
    m.run()
    w = m.procs["watcher"][0]
    assert w.calls == ["signal", "kill"]  # CTRL_BREAK (or terminate), wait, kill
    assert m.log.msgs()[-1] == "done"


def test_main_stops_the_watcher_when_a_core_process_dies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "_watcher_enabled", lambda *_a: True)
    m = _Main(monkeypatch, iterations=50)
    m.on_sleep = lambda mm: mm.procs["dash"][0].exit(1) if mm.sleeps == 3 else None
    m.run()
    assert "core_process_down_stopping" in m.log.msgs("ERROR")
    assert m.procs["watcher"][0].calls == ["signal", "kill"]
    assert m.procs["api"][0].calls == ["signal", "kill"]


def test_main_watcher_that_raises_on_shutdown_cannot_skip_the_core_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(launcher, "_watcher_enabled", lambda *_a: True)
    m = _Main(monkeypatch)
    m.watcher_hostile = True
    m.run()
    assert "watcher" in m.procs
    for kind in ("api", "orch", "dash"):
        assert m.procs[kind][0].calls == ["signal", "kill"]
    assert m.log.msgs()[-1] == "done"
    assert {"watcher_stop_failed", "watcher_kill_failed"} <= set(m.log.msgs("ERROR"))


def test_watcher_started_is_stored_even_if_logging_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BadLog(_Log):
        def info(self, msg: str, *a: Any, **k: Any) -> None:
            raise RuntimeError("log broke")

    child = _Proc(launcher.WATCHER_CMD)
    monkeypatch.setattr(launcher, "_watcher_enabled", lambda *_a: True)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_k: child)
    sup = launcher._WatcherSupervisor([], _BadLog())  # type: ignore[arg-type]
    sup.start(0.0)
    assert sup.proc is child  # a running watcher is never left unreferenced


def test_failed_alert_thread_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(launcher.threading, "Thread", _boom)
    log = _Log()
    assert launcher._push_alert_async("x", log) is None  # type: ignore[arg-type]
    assert "watcher_alert_thread_failed" in log.msgs("WARNING")
