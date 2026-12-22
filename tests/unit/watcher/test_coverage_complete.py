"""Coverage list: every loop, route, table, strategy and page the system has is listed as
watched (by a real check) or NOT WATCHED (with a reason). Nothing is silent."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from src.watcher import coverage
from src.watcher.checks import ALL_CHECKS
from src.watcher.config import load_watcher_config
from src.watcher.coverage import CoverageItem, coverage_report, discover, enabled_check_ids

_RAW = json.loads(coverage.DEFAULT_PATH.read_text(encoding="utf-8"))
_CHECK_IDS = {c.id for c in ALL_CHECKS}
_DISCOVERED_KINDS = ("loop", "route", "table", "strategy", "page")


def _ids(entry: dict) -> list[str]:
    c = entry.get("check")
    return [] if c is None else [c] if isinstance(c, str) else list(c)


def test_every_discovered_item_has_a_coverage_entry() -> None:
    found = discover()
    missing = [
        f"{kind}: {name}"
        for kind in _DISCOVERED_KINDS
        for name in sorted(found[kind])
        if name not in _RAW.get(kind, {})
    ]
    assert not missing, "no coverage entry for:\n" + "\n".join(missing)


def test_no_entry_for_something_that_no_longer_exists() -> None:
    found = discover()
    stale = [
        f"{kind}: {name}"
        for kind in _DISCOVERED_KINDS
        for name in sorted(_RAW.get(kind, {}))
        if name not in found[kind]
    ]
    assert not stale, "coverage.json lists items that are gone:\n" + "\n".join(stale)


def test_every_check_reference_exists() -> None:
    bad = [
        f"{kind}: {name} -> {c}"
        for kind, entries in _RAW.items()
        for name, e in entries.items()
        for c in _ids(e)
        if c not in _CHECK_IDS
    ]
    assert not bad, f"coverage.json names checks that are not registered: {bad}"


def test_no_entry_has_both_or_neither() -> None:
    bad = [
        f"{kind}: {name}"
        for kind, entries in _RAW.items()
        for name, e in entries.items()
        if ("check" in e) == ("not_watched" in e) or not (e.get("check") or e.get("not_watched"))
    ]
    assert not bad, f"each entry needs exactly one of check / not_watched: {bad}"


def test_item_rejects_both_or_neither() -> None:
    with pytest.raises(ValueError):
        CoverageItem("loop", "x", "live.loop_stale", "reason")
    with pytest.raises(ValueError):
        CoverageItem("loop", "x", None, None)


def test_discover_loops_routes_on_sample_text(tmp_path: Path) -> None:
    orch = (
        "await asyncio.gather(\n"
        '    watched("_plain_loop", _plain_loop()),\n'
        '    *(watched(f"_multi_loop[{_i}]", _c) for _i, _c in enumerate(tasks)),\n'
        "    watched(\n"
        '        "_wrapped_loop",\n'
        "        _wrapped_loop(),\n"
        "    ),\n"
        ")\n"
    )
    api = (
        '@app.get("/api/thing")\n'
        '@app.post("/api/thing/{item_id}/go")\n'
        '@app.websocket("/ws")\n'
        'def not_a_route(): "@app.get(no quote)"\n'
    )
    got = coverage.parse_loops(orch)
    assert got == {"_plain_loop", "_multi_loop[{_i}]", "_wrapped_loop"}
    assert coverage.parse_routes(api) == {
        "GET /api/thing",
        "POST /api/thing/{item_id}/go",
        "WEBSOCKET /ws",
    }
    assert coverage.parse_routes(
        'router = APIRouter(prefix="/api/x")\n@router.get("/a/{s}")\n'
    ) == {"GET /api/x/a/{s}"}


def test_discover_finds_the_known_items() -> None:
    found = discover()
    assert {"_crm_loop", "_monitor_loop[{_i}]", "_closed_fill_sweep_loop"} <= found["loop"]
    assert "GET /api/alerts" in found["route"]
    assert "GET /api/news/feed" in found["route"]  # served through the news router
    assert "order_intents" in found["table"]
    assert "overview" in found["page"]
    assert "llm_swing_agent" in found["strategy"]


def test_report_has_every_kind_with_real_check_ids() -> None:
    items = coverage_report()
    assert {i.kind for i in items} >= set(_DISCOVERED_KINDS)
    assert all((i.check_id is None) != (i.reason is None) for i in items)
    assert all(i.check_id in _CHECK_IDS for i in items if i.check_id)


def test_the_ticking_loops_map_to_loop_stale() -> None:
    """The loops in watcher.json `loops` are the ones that call tick(); they map to
    live.loop_stale, and nothing else does."""
    cfg = load_watcher_config()
    mapped = {n for n, e in _RAW["loop"].items() if _ids(e) == ["live.loop_stale"]}
    expected = {n.split("[")[0] for n in mapped}
    assert expected == set(cfg.loops)
    assert len(mapped) == 15
    assert all(_ids(e) in ([], ["live.loop_stale"]) for e in _RAW["loop"].values())


_STARTUP_ONLY = {"_startup_ohlcv_backfill", "worker_pool", "supervisor", "ingester"}
_LONG_RUNNING_ONE_SHOT = {
    "_notifier_supervisor_loop",
    "_kite_token_refresh_loop",
    "_angel_token_refresh_loop",
    "_flattrade_token_refresh_loop",
    "_options_seller_vol_loop",
}


def test_one_shot_loops_each_get_their_true_reason() -> None:
    """Read from the code: four start tasks or run once and return; the rest are long-running
    loops whose exit is ignored by design, so a crash is caught but a hang is not."""
    cfg = load_watcher_config()
    one_shot = set(cfg.checks["live.loop_dead"]["one_shot"])
    assert one_shot == _STARTUP_ONLY | _LONG_RUNNING_ONE_SHOT | {"_flattrade_stop_watchdog_loop"}
    assert "_fix_request_loop" not in one_shot  # it exits only when the engine stops
    for name in _STARTUP_ONLY:
        assert _RAW["loop"][name]["not_watched"].startswith("runs once at startup")
    for name in _LONG_RUNNING_ONE_SHOT:
        r = _RAW["loop"][name]["not_watched"]
        assert "an exit is ignored by design (one_shot)" in r, name
        assert "a crash is reported by live.loop_dead" in r and "a hang" in r, name
    assert "token's own age" in _RAW["loop"]["_kite_token_refresh_loop"]["not_watched"]
    for name in ("worker_pool", "supervisor", "ingester"):
        assert "not watched" in _RAW["loop"][name]["note"]


def test_flattrade_stop_watchdog_note_says_exit_is_not_reported() -> None:
    e = _RAW["loop"]["_flattrade_stop_watchdog_loop"]
    assert e["check"] == "live.loop_stale"
    assert "a hang is seen while it is running" in e["note"]
    assert "an exit, or never starting, is not reported" in e["note"]
    assert "one_shot" in e["note"] and "conditional" in e["note"]


def test_loop_dead_wording_stays_true_when_that_check_is_off() -> None:
    plain = [
        n
        for n, e in _RAW["loop"].items()
        if "not_watched" in e and n not in _STARTUP_ONLY | _LONG_RUNNING_ONE_SHOT
    ]
    assert len(plain) == 41
    for n in plain:
        r = _RAW["loop"][n]["not_watched"]
        assert "live.loop_dead only while that check is enabled" in r, n


def test_order_intents_is_not_watched_with_the_reason() -> None:
    by = {(i.kind, i.name): i for i in coverage_report()}
    item = by[("table", "order_intents")]
    assert item.check_id is None
    assert item.reason == "state never advances past SUBMITTED; needs investigation"


def test_repeat_failure_is_listed_as_not_watched() -> None:
    by = {(i.kind, i.name): i for i in coverage_report()}
    item = by[("behavior", "order_retried_repeatedly")]
    assert item.check_id is None
    assert item.reason == "retry_count is never persisted by the engine"


def test_notes_for_unfilled_and_candles_stale() -> None:
    by = {(i.kind, i.name): i for i in coverage_report()}
    cnc = by[("table", "trades")].note or ""
    assert "orders.unfilled" in cnc and "no engine-side expiry" in cnc
    candles = by[("table", "ohlcv_candles")].note or ""
    assert "09:45" in candles and "15:15" in candles and "every symbol" in candles


def test_supervisor_internals_are_not_watched() -> None:
    by = {(i.kind, i.name): i for i in coverage_report()}
    for name in ("supervisor", "worker_pool", "ingester"):
        assert by[("loop", name)].check_id is None


def test_disabled_check_shows_not_watched(tmp_path: Path) -> None:
    cov = tmp_path / "coverage.json"
    cov.write_text(
        json.dumps(
            {
                "loop": {"_a": {"check": "live.loop_stale"}, "_b": {"check": "orders.unfilled"}},
                "table": {
                    "t": {"check": "ghost.check"},
                    "u": {"not_watched": "later"},
                    "v": {"check": ["live.loop_stale", "orders.unfilled"]},
                },
            }
        ),
        encoding="utf-8",
    )
    enabled = {"orders.unfilled"}  # loop_stale switched off; ghost.check never registered
    by = {(i.kind, i.name): i for i in coverage_report(cov, enabled_checks=enabled)}
    assert by[("loop", "_b")].check_id == "orders.unfilled"
    assert by[("loop", "_a")].check_id is None
    assert "switched off" in (by[("loop", "_a")].reason or "")
    assert by[("table", "t")].check_id is None
    assert "not registered" in (by[("table", "t")].reason or "")
    assert by[("table", "u")].reason == "later"
    assert by[("table", "v")].check_id == "orders.unfilled"  # first of the list still running


def test_enabled_check_ids_honours_enabled_false() -> None:
    cfg = {"orders.unfilled": {"enabled": False}, "orders.no_stop": {}, "live.loop_stale": {}}
    got = enabled_check_ids(cfg)
    assert "orders.unfilled" not in got
    assert {"orders.no_stop", "live.loop_stale"} <= got
    assert got <= _CHECK_IDS


def test_summarize_counts_per_kind() -> None:
    items = [
        CoverageItem("loop", "a", "live.loop_stale", None),
        CoverageItem("loop", "b", None, "later", note="n"),
        CoverageItem("table", "t", None, "other"),
    ]
    s = coverage.summarize(items)
    assert s["counts"]["loop"] == {"total": 2, "watched": 1, "partial": 0, "notWatched": 1}
    assert s["counts"]["table"] == {"total": 1, "watched": 0, "partial": 0, "notWatched": 1}
    assert s["totals"] == {"total": 3, "watched": 1, "partial": 0, "notWatched": 2}
    assert s["notWatched"]["loop"] == [{"name": "b", "reason": "later", "note": "n"}]


def test_discover_tables_skip_comments_and_dropped(tmp_path: Path) -> None:
    for rel, text in {
        "src/api/server.py": '@app.get("/api/x")\n',
        "src/orchestrator.py": 'watched("_a", _a())\n',
        "config/strategies_registry.json": '{"strategies": [{"name": "faketrat"}]}',
        "dashboard_react/src/components/Layout.tsx": "{ id: 'home', label: 'Home' }",
        "migrations/001.sql": (
            "-- a CREATE TABLE IF NOT EXISTS was then a no-op\n"
            "CREATE TABLE IF NOT EXISTS Fake_One (id INT);\nCREATE TABLE fake_two (id INT);\n"
        ),
        "migrations/002.sql": "DROP TABLE IF EXISTS fake_two;\n",
    }.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    got = discover(tmp_path)
    assert got["table"] == {"fake_one"}
    assert got["route"] == {"GET /api/x"}
    assert got["strategy"] == {"faketrat"} and got["page"] == {"home"}


def test_watcher_switched_off_means_nothing_is_covered() -> None:
    """A switched-off watcher runs no check, so no item is covered."""
    every = {c.id for c in ALL_CHECKS}
    for items in (
        coverage_report(watcher_enabled=False),
        coverage_report(enabled_checks=every, watcher_enabled=False),
    ):
        assert all(i.check_id is None for i in items)
        assert all(i.status == "NOT_WATCHED" for i in items)
        crm = next(i for i in items if i.name == "_crm_loop")
        assert crm.reason == "watcher is switched off in config/watcher.json"
        assert crm.checks == (("live.loop_stale", False),)
        # an item that was never covered keeps its own real reason
        intents = next(i for i in items if i.name == "order_intents")
        assert intents.reason == "state never advances past SUBMITTED; needs investigation"
        assert coverage.summarize(items)["totals"]["watched"] == 0


def test_list_of_checks_is_covered_partial_or_not_watched(tmp_path: Path) -> None:
    cov = tmp_path / "coverage.json"
    cov.write_text(
        json.dumps({"table": {"t": {"check": ["orders.unfilled", "orders.no_stop", "ghost.x"]}}}),
        encoding="utf-8",
    )

    def item(enabled: set[str]) -> CoverageItem:
        return coverage_report(cov, enabled_checks=enabled)[0]

    both = item({"orders.unfilled", "orders.no_stop", "ghost.x"})
    assert both.status == "COVERED" and both.checks == (
        ("orders.unfilled", True),
        ("orders.no_stop", True),
        ("ghost.x", True),
    )
    part = item({"orders.no_stop"})
    assert part.status == "PARTIAL" and part.check_id == "orders.no_stop" and part.reason is None
    assert part.checks == (
        ("orders.unfilled", False),
        ("orders.no_stop", True),
        ("ghost.x", False),
    )
    none = item(set())
    assert none.status == "NOT_WATCHED" and none.check_id is None
    assert coverage.summarize([part])["counts"]["table"] == {
        "total": 1,
        "watched": 0,
        "partial": 1,
        "notWatched": 0,
    }
