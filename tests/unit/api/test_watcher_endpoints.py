"""Dashboard API: /api/watcher/* (status, incidents, the three actions, coverage).

The DB is a fake pool; the SQL itself was checked against a TEMP table (see the Task 12 report).
Values are made up.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException
from src.api import server
from src.watcher.checks import ALL_CHECKS
from src.watcher.config import load_watcher_config
from src.watcher.status import STATUSES

NOW = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)


class _Pool:
    """Answers by the table / statement the SQL touches; records every call."""

    def __init__(
        self,
        *,
        age: float | None = 5.0,
        check_rows: list[dict[str, Any]] | None = None,
        open_rows: list[dict[str, Any]] | None = None,
        incidents: list[dict[str, Any]] | None = None,
        open_incidents: list[dict[str, Any]] | None = None,
        muted: list[dict[str, Any]] | None = None,
        fail_muted: Exception | None = None,
        updated: dict[str, Any] | None = None,
        lifecycle: str | None = None,
        fail: Exception | None = None,
    ) -> None:
        self.age, self.check_rows, self.open_rows = age, check_rows or [], open_rows or []
        self.incidents, self.updated, self.lifecycle = incidents or [], updated, lifecycle
        self.open_incidents = open_incidents or []
        self.muted, self.fail_muted = muted or [], fail_muted
        self.fail = fail
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _go(self, sql: str, args: tuple[Any, ...]) -> None:
        self.calls.append((sql, args))
        if self.fail is not None:
            raise self.fail

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self._go(sql, args)
        if "engine_heartbeats" in sql:
            return None if self.age is None else {"age": self.age}
        if sql.lstrip().startswith("UPDATE"):
            return self.updated
        return None if self.lifecycle is None else {"lifecycle": self.lifecycle}

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self._go(sql, args)
        if "watcher_check_runs" in sql:
            return self.check_rows
        if "GROUP BY severity" in sql:
            return self.open_rows
        if sql.startswith("SELECT invariant_id, severity, evidence"):
            return self.open_incidents
        if "lifecycle = 'NOT_A_BUG' AND muted_until > now()" in sql:
            if self.fail_muted is not None:
                raise self.fail_muted
            return [r for r in self.muted if r["muted_until"] > datetime.now(UTC)]
        return self.incidents


@pytest.fixture
def cfg(monkeypatch):
    """The shipped config with the watcher switched OFF (the shipped file itself has it on)."""
    c = replace(load_watcher_config(), enabled=False)
    monkeypatch.setattr(server, "_watcher_cfg", lambda: c)
    return c


@pytest.fixture
def live(monkeypatch, cfg):
    """The shipped config with the watcher switched on."""
    c = replace(cfg, enabled=True)
    monkeypatch.setattr(server, "_watcher_cfg", lambda: c)
    return c


def _use(monkeypatch, pool: _Pool | None) -> None:
    monkeypatch.setattr(server, "_db_pool", pool)


def _body(resp: Any) -> Any:
    return json.loads(resp.body)


def _incident(**kw: Any) -> dict[str, Any]:
    row = {
        "id": 7,
        "invariant_id": "orders.no_stop",
        "severity": "P1",
        "mode": "paper",
        "message": "TESTSYM has no stop",
        "evidence": '{"symbol": "TESTSYM"}',
        "created_at": NOW,
        "last_seen": NOW,
        "occurrences": 3,
        "acknowledged_at": None,
        "lifecycle": "OPEN",
        "notified_at": NOW,
    }
    row.update(kw)
    return row


# --- status ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_reports_watcher_down_when_heartbeat_old(monkeypatch, cfg):
    _use(monkeypatch, _Pool(age=cfg.heartbeat_dead_s + 1.0))
    out = await server.get_watcher_status()
    assert out["alive"] is False
    assert out["heartbeatAgeS"] == pytest.approx(cfg.heartbeat_dead_s + 1.0)


@pytest.mark.asyncio
async def test_status_reports_watcher_down_when_heartbeat_missing(monkeypatch, cfg):
    _use(monkeypatch, _Pool(age=None))
    out = await server.get_watcher_status()
    assert out["alive"] is False and out["heartbeatAgeS"] is None


@pytest.mark.asyncio
async def test_status_alive_and_enabled_are_separate_facts(monkeypatch, cfg):
    _use(monkeypatch, _Pool(age=10.0))
    out = await server.get_watcher_status()
    assert out["alive"] is True
    assert out["enabled"] is cfg.enabled  # switched off: "off" is not "down"
    assert out["enabled"] is False


def _run(check_id: str, status: str = "OK", age_s: float = 10.0, **kw: Any) -> dict[str, Any]:
    row = {
        "check_id": check_id,
        "grp": check_id.split(".")[0],
        "status": status,
        "last_run": NOW,
        "age_s": age_s,
        "findings": 0,
        "detail": None,
    }
    row.update(kw)
    return row


def _by_id(out: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["checkId"]: c for c in out["checks"]}


@pytest.mark.asyncio
async def test_status_lists_every_registered_check_and_open_counts(monkeypatch, live):
    pool = _Pool(
        check_rows=[_run("orders.no_stop", "FINDING", findings=2, detail="2 open")],
        open_rows=[{"severity": "P1", "n": 1}, {"severity": "P3", "n": 4}],
    )
    _use(monkeypatch, pool)
    out = await server.get_watcher_status()
    checks = _by_id(out)
    assert set(checks) == {c.id for c in ALL_CHECKS}  # built from the registry, not from rows
    assert checks["orders.no_stop"] == {
        "checkId": "orders.no_stop",
        "group": "orders",
        "status": "FINDING",
        "lastRun": NOW.isoformat(),
        "findings": 2,
        "detail": "2 open",
        "segments": ["Swing", "Intraday", "Options"],
    }
    assert out["open"] == {"P1": 1, "P2": 0, "P3": 4}
    assert out["statusList"] == list(STATUSES)


@pytest.mark.asyncio
async def test_status_check_that_never_ran_is_no_run(monkeypatch, live):
    _use(monkeypatch, _Pool(check_rows=[_run("orders.no_stop")]))
    checks = _by_id(await server.get_watcher_status())
    assert checks["orders.unfilled"]["status"] == "NO_RUN"
    assert checks["orders.unfilled"]["lastRun"] is None
    assert checks["orders.no_stop"]["status"] == "OK"  # the only healthy case


@pytest.mark.asyncio
async def test_status_old_run_is_stale(monkeypatch, live):
    interval = next(c.interval_s for c in ALL_CHECKS if c.id == "orders.no_stop")
    rows = [_run("orders.no_stop", age_s=3 * interval + 1), _run("orders.unfilled", age_s=5.0)]
    _use(monkeypatch, _Pool(check_rows=rows))
    checks = _by_id(await server.get_watcher_status())
    assert checks["orders.no_stop"]["status"] == "STALE"
    assert checks["orders.unfilled"]["status"] == "OK"


@pytest.mark.asyncio
async def test_status_enabled_but_dead_watcher_shows_every_check_stale(monkeypatch, live):
    _use(monkeypatch, _Pool(age=live.heartbeat_dead_s + 1.0, check_rows=[_run("orders.no_stop")]))
    out = await server.get_watcher_status()
    assert out["alive"] is False
    assert {c["status"] for c in out["checks"]} == {"STALE"}


@pytest.mark.asyncio
async def test_status_watcher_switched_off_shows_every_check_not_watched(monkeypatch, cfg):
    assert cfg.enabled is False
    _use(monkeypatch, _Pool(age=1.0, check_rows=[_run("orders.no_stop")]))  # a stale OK row exists
    out = await server.get_watcher_status()
    assert out["enabled"] is False
    assert {c["status"] for c in out["checks"]} == {"NOT_WATCHED"}


@pytest.mark.asyncio
async def test_status_not_judged_is_passed_through(monkeypatch, live):
    _use(monkeypatch, _Pool(check_rows=[_run("live.candles_stale", "NOT_JUDGED")]))
    assert _by_id(await server.get_watcher_status())["live.candles_stale"]["status"] == "NOT_JUDGED"


@pytest.mark.asyncio
async def test_status_open_count_sql_excludes_muted_and_other_sources(monkeypatch, cfg):
    pool = _Pool()
    _use(monkeypatch, pool)
    await server.get_watcher_status()
    sql = next(s for s, _ in pool.calls if "GROUP BY severity" in s)
    assert "source = 'watcher'" in sql and "lifecycle = 'OPEN'" in sql
    assert "muted_until IS NULL OR muted_until <= now()" in sql


@pytest.mark.asyncio
async def test_status_segments_all_ok_when_every_check_is_fresh_ok(monkeypatch, live):
    _use(monkeypatch, _Pool(check_rows=[_run(c.id) for c in ALL_CHECKS]))
    out = await server.get_watcher_status()
    assert list(out["segments"]) == ["Swing", "Intraday", "Options", "System", "Logs"]
    assert {v["status"] for v in out["segments"].values()} == {"OK"}


@pytest.mark.asyncio
async def test_status_segments_come_from_open_incidents(monkeypatch, live):
    pool = _Pool(
        check_rows=[_run(c.id) for c in ALL_CHECKS],
        open_incidents=[
            {
                "invariant_id": "orders.no_stop",
                "severity": "P1",
                "evidence": '{"segment": "Intraday"}',
            },
            {"invariant_id": "logs.error_burst", "severity": "P2", "evidence": "{}"},
        ],
    )
    _use(monkeypatch, pool)
    seg = (await server.get_watcher_status())["segments"]
    assert {k: (v["status"], v["open"]) for k, v in seg.items()} == {
        "Swing": ("OK", 0),
        "Intraday": ("ACTION", 1),
        "Options": ("OK", 0),
        "System": ("OK", 0),
        "Logs": ("FINDING", 1),
    }
    sql = next(s for s, _ in pool.calls if s.startswith("SELECT invariant_id, severity, evidence"))
    assert "source = 'watcher'" in sql and "lifecycle = 'OPEN'" in sql
    assert "muted_until IS NULL OR muted_until <= now()" in sql


@pytest.mark.asyncio
async def test_status_segments_of_a_dead_watcher_are_stale(monkeypatch, live):
    rows = [_run(c.id) for c in ALL_CHECKS]
    _use(monkeypatch, _Pool(age=live.heartbeat_dead_s + 1.0, check_rows=rows))
    seg = (await server.get_watcher_status())["segments"]
    assert {v["status"] for v in seg.values()} == {"STALE"}


@pytest.mark.asyncio
async def test_status_segments_of_a_disabled_watcher_are_not_watched(monkeypatch, cfg):
    _use(monkeypatch, _Pool(age=1.0, check_rows=[_run(c.id) for c in ALL_CHECKS]))
    seg = (await server.get_watcher_status())["segments"]
    assert {v["status"] for v in seg.values()} == {"NOT_WATCHED"}


def _finding_rows() -> list[dict[str, Any]]:
    return [
        _run(c.id, "FINDING", findings=1) if c.id == "logs.error_burst" else _run(c.id)
        for c in ALL_CHECKS
    ]


def _mute(until: timedelta) -> dict[str, Any]:
    return {"invariant_id": "logs.error_burst", "muted_until": datetime.now(UTC) + until}


@pytest.mark.parametrize(
    ("muted", "expected"),
    [
        ([_mute(timedelta(days=2))], "OK"),
        ([], "FINDING"),
        ([_mute(timedelta(days=-2))], "FINDING"),
    ],
    ids=["active-mute", "no-rows", "expired-mute"],
)
@pytest.mark.asyncio
async def test_status_finding_run_is_green_only_when_an_active_mute_accounts_for_it(
    monkeypatch, live, muted, expected
):
    pool = _Pool(check_rows=_finding_rows(), muted=muted)
    _use(monkeypatch, pool)
    seg = (await server.get_watcher_status())["segments"]
    assert seg["Logs"] == {"status": expected, "open": 0, "checks": 5}
    sql = next(s for s, _ in pool.calls if "NOT_A_BUG" in s)
    assert "source = 'watcher'" in sql


@pytest.mark.asyncio
async def test_status_muted_query_failure_is_503(monkeypatch, live):
    _use(monkeypatch, _Pool(check_rows=_finding_rows(), fail_muted=RuntimeError("boom")))
    resp = await server.get_watcher_status()
    assert resp.status_code == 503 and "segments" not in _body(resp)


@pytest.mark.asyncio
async def test_status_check_that_is_switched_off_is_not_watched(monkeypatch, live):
    off = replace(live, checks={**live.checks, "orders.no_stop": {"enabled": False}})
    monkeypatch.setattr(server, "_watcher_cfg", lambda: off)
    _use(monkeypatch, _Pool(check_rows=[_run("orders.no_stop")]))
    checks = _by_id(await server.get_watcher_status())
    assert checks["orders.no_stop"]["status"] == "NOT_WATCHED"  # never its stale last OK row
    assert checks["orders.unfilled"]["status"] == "NO_RUN"


@pytest.mark.asyncio
async def test_status_db_failure_is_503_without_the_connection_string(monkeypatch, cfg, caplog):
    secret = "postgresql://user:hunter2@host/db"
    _use(monkeypatch, _Pool(fail=RuntimeError(f"connect failed {secret}")))
    with caplog.at_level("WARNING"):
        resp = await server.get_watcher_status()
    assert resp.status_code == 503
    assert "error" in _body(resp) and "hunter2" not in resp.body.decode()
    assert caplog.records  # logged


@pytest.mark.asyncio
async def test_status_without_a_pool_is_503(monkeypatch, cfg):
    _use(monkeypatch, None)
    resp = await server.get_watcher_status()
    assert resp.status_code == 503 and "error" in _body(resp)


# --- incidents ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_incidents_open_lists_watcher_rows(monkeypatch):
    pool = _Pool(incidents=[_incident()])
    _use(monkeypatch, pool)
    out = await server.get_watcher_incidents(state="open")
    assert out == [
        {
            "id": 7,
            "checkId": "orders.no_stop",
            "severity": "P1",
            "mode": "paper",
            "message": "TESTSYM has no stop",
            "evidence": {"symbol": "TESTSYM"},
            "createdAt": NOW.isoformat(),
            "lastSeen": NOW.isoformat(),
            "occurrences": 3,
            "acknowledgedAt": None,
            "lifecycle": "OPEN",
            "notifiedAt": NOW.isoformat(),
        }
    ]
    sql = pool.calls[0][0]
    assert "source = 'watcher'" in sql and "lifecycle = 'OPEN'" in sql
    assert "ORDER BY created_at DESC" in sql and "LIMIT 200" in sql


@pytest.mark.asyncio
async def test_incidents_recent_is_limited_to_seven_days(monkeypatch):
    pool = _Pool(incidents=[])
    _use(monkeypatch, pool)
    assert await server.get_watcher_incidents(state="recent") == []
    sql = pool.calls[0][0]
    assert "source = 'watcher'" in sql and "interval '7 days'" in sql and "LIMIT 200" in sql


@pytest.mark.asyncio
async def test_incidents_bad_state_is_422(monkeypatch):
    _use(monkeypatch, _Pool())
    with pytest.raises(HTTPException) as ei:
        await server.get_watcher_incidents(state="all")
    assert ei.value.status_code == 422


@pytest.mark.asyncio
async def test_incidents_evidence_already_decoded_and_null(monkeypatch):
    rows = [_incident(evidence={"a": 1}), _incident(id=8, evidence=None)]
    _use(monkeypatch, _Pool(incidents=rows))
    out = await server.get_watcher_incidents(state="open")
    assert out[0]["evidence"] == {"a": 1} and out[1]["evidence"] is None


@pytest.mark.asyncio
async def test_incidents_db_failure_is_503(monkeypatch):
    _use(monkeypatch, _Pool(fail=RuntimeError("boom")))
    resp = await server.get_watcher_incidents(state="open")
    assert resp.status_code == 503 and "error" in _body(resp)


# --- actions --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ack_sets_acknowledged_at_and_is_idempotent(monkeypatch):
    pool = _Pool(updated={"id": 7, "lifecycle": "OPEN", "acknowledged_at": NOW})
    _use(monkeypatch, pool)
    first = await server.post_watcher_incident_ack(7)
    second = await server.post_watcher_incident_ack(7)
    assert first == second == {"id": 7, "lifecycle": "OPEN", "acknowledgedAt": NOW.isoformat()}
    sql, args = pool.calls[0]
    assert "COALESCE(acknowledged_at, now())" in sql  # a second ack keeps the first time
    assert "source = 'watcher'" in sql and args == (7,)


@pytest.mark.asyncio
async def test_resolve_marks_resolved(monkeypatch):
    pool = _Pool(updated={"id": 7})
    _use(monkeypatch, pool)
    assert await server.post_watcher_incident_resolve(7) == {"id": 7, "lifecycle": "RESOLVED"}
    sql, args = pool.calls[0]
    assert "lifecycle = 'RESOLVED'" in sql and "source = 'watcher'" in sql and args == (7,)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["ack", "resolve", "nab"])
async def test_actions_on_unknown_or_engine_row_are_404(monkeypatch, action):
    _use(monkeypatch, _Pool(updated=None, lifecycle=None))  # no source='watcher' row matches
    with pytest.raises(HTTPException) as ei:
        await _call(action, 99)
    assert ei.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["resolve", "nab"])
async def test_resolve_and_not_a_bug_on_resolved_row_are_409(monkeypatch, action):
    _use(monkeypatch, _Pool(updated=None, lifecycle="RESOLVED"))
    with pytest.raises(HTTPException) as ei:
        await _call(action, 7)
    assert ei.value.status_code == 409
    assert "already resolved" in str(ei.value.detail).lower()


async def _call(action: str, incident_id: int) -> Any:
    if action == "ack":
        return await server.post_watcher_incident_ack(incident_id)
    if action == "resolve":
        return await server.post_watcher_incident_resolve(incident_id)
    return await server.post_watcher_incident_not_a_bug(
        incident_id, {"reason": "known TESTSYM quirk", "days": 3}
    )


@pytest.mark.asyncio
async def test_not_a_bug_requires_reason(monkeypatch):
    pool = _Pool(updated={"id": 7, "muted_until": NOW})
    _use(monkeypatch, pool)
    for body in ({}, {"days": 3}, {"reason": "", "days": 3}, {"reason": "  \n\t ", "days": 3}):
        with pytest.raises(HTTPException) as ei:
            await server.post_watcher_incident_not_a_bug(7, body)
        assert ei.value.status_code == 422
    assert pool.calls == []  # nothing was written


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [0, 91, -1, 1.5, "3", True, None])
async def test_not_a_bug_days_must_be_1_to_90(monkeypatch, days):
    pool = _Pool(updated={"id": 7, "muted_until": NOW})
    _use(monkeypatch, pool)
    with pytest.raises(HTTPException) as ei:
        await server.post_watcher_incident_not_a_bug(7, {"reason": "ok", "days": days})
    assert ei.value.status_code == 422 and pool.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [1, 90])
async def test_not_a_bug_accepts_the_day_limits(monkeypatch, days):
    _use(monkeypatch, _Pool(updated={"id": 7, "muted_until": NOW}))
    out = await server.post_watcher_incident_not_a_bug(7, {"reason": "ok", "days": days})
    assert out["lifecycle"] == "NOT_A_BUG"


@pytest.mark.asyncio
async def test_not_a_bug_trims_caps_and_parameterises_the_reason(monkeypatch):
    pool = _Pool(updated={"id": 7, "muted_until": NOW})
    _use(monkeypatch, pool)
    reason = "  '; DROP TABLE trades; --" + "x" * 600
    out = await server.post_watcher_incident_not_a_bug(7, {"reason": reason, "days": 5})
    sql, args = pool.calls[0]
    assert out == {"id": 7, "lifecycle": "NOT_A_BUG", "mutedUntil": NOW.isoformat()}
    assert args[0] == 7 and args[2] == 5
    assert args[1] == reason.strip()[:500] and len(args[1]) == 500
    assert "DROP TABLE" not in sql and "source = 'watcher'" in sql
    assert "lifecycle = 'NOT_A_BUG'" in sql and "mute_reason" in sql and "muted_until" in sql


@pytest.mark.asyncio
async def test_action_db_failure_is_503(monkeypatch):
    _use(monkeypatch, _Pool(fail=RuntimeError("boom")))
    resp = await server.post_watcher_incident_resolve(7)
    assert resp.status_code == 503 and "error" in _body(resp)


# --- coverage -------------------------------------------------------------------------------


def test_coverage_lists_items_counts_and_not_watched(monkeypatch, live):
    out = server.get_watcher_coverage()
    assert out["enabled"] is True
    kinds = {i["kind"] for i in out["items"]}
    assert {"loop", "route", "table", "strategy", "page", "behavior"} <= kinds
    t = out["totals"]
    assert t["total"] == len(out["items"]) == t["watched"] + t["partial"] + t["notWatched"]
    assert t["notWatched"] == sum(len(v) for v in out["notWatched"].values())
    assert sum(v["total"] for v in out["counts"].values()) == t["total"]
    crm = next(i for i in out["items"] if i["name"] == "_crm_loop")
    assert crm == {
        "kind": "loop",
        "name": "_crm_loop",
        "status": "COVERED",
        "checkId": "live.loop_stale",
        "checks": [{"id": "live.loop_stale", "enabled": True}],
        "reason": None,
        "note": None,
    }
    intents = next(r for r in out["notWatched"]["table"] if r["name"] == "order_intents")
    assert intents["reason"] == "state never advances past SUBMITTED; needs investigation"


def test_coverage_with_the_watcher_switched_off_covers_nothing(monkeypatch, cfg):
    out = server.get_watcher_coverage()  # switched-off config
    assert out["enabled"] is False
    assert out["totals"]["watched"] == 0 and out["totals"]["partial"] == 0
    crm = next(i for i in out["items"] if i["name"] == "_crm_loop")
    assert crm["status"] == "NOT_WATCHED" and crm["checkId"] is None
    assert crm["reason"] == "watcher is switched off in config/watcher.json"


def test_coverage_shows_a_switched_off_check_as_not_watched_and_partial(monkeypatch, live):
    off = replace(live, checks={**live.checks, "live.loop_stale": {"enabled": False}})
    monkeypatch.setattr(server, "_watcher_cfg", lambda: off)
    out = server.get_watcher_coverage()
    crm = next(i for i in out["items"] if i["name"] == "_crm_loop")
    assert crm["checkId"] is None and "switched off" in crm["reason"]
    # engine_heartbeats is read by three checks; one of them is off: partial
    hb = next(i for i in out["items"] if i["name"] == "engine_heartbeats")
    assert hb["status"] == "PARTIAL"
    assert {"id": "live.loop_stale", "enabled": False} in hb["checks"]
    assert out["totals"]["partial"] >= 1
    assert any(r["name"] == "engine_heartbeats" for r in out["partial"]["table"])


def test_coverage_unreadable_config_is_503(monkeypatch):
    def boom() -> Any:
        raise ValueError("watcher config unreadable: C:/x")

    monkeypatch.setattr(server, "_watcher_cfg", boom)
    resp = server.get_watcher_coverage()
    assert resp.status_code == 503 and "error" in _body(resp)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", [2**63, 10**30, 0, -5])
async def test_action_with_an_id_outside_bigint_is_404_not_503(monkeypatch, bad_id):
    pool = _Pool()
    _use(monkeypatch, pool)
    for call in (
        server.post_watcher_incident_ack(bad_id),
        server.post_watcher_incident_resolve(bad_id),
        server.post_watcher_incident_not_a_bug(bad_id, {"reason": "ok", "days": 3}),
    ):
        with pytest.raises(HTTPException) as ei:
            await call
        assert ei.value.status_code == 404
    assert pool.calls == []


def test_coverage_handler_is_a_plain_def_so_fastapi_runs_it_in_a_thread() -> None:
    """It re-reads orchestrator.py and the migrations (~150 ms); on the event loop it would block
    /api/agent_status, which the launcher polls."""
    import inspect

    assert not inspect.iscoroutinefunction(server.get_watcher_coverage)
