"""Check status shown to the dashboard: only a fresh OK of an enabled, alive watcher is healthy."""

from __future__ import annotations

import pytest
from src.watcher.checks import ALL_CHECKS
from src.watcher.segments import MARKET_HOURS_ONLY, SEGMENTS
from src.watcher.status import HEALTHY, STATUSES, display_status, segment_summary

KW = {"watcher_enabled": True, "check_enabled": True, "alive": True}
TRIO = ("Swing", "Intraday", "Options")
REGISTERED = [c.id for c in ALL_CHECKS]
FRESH_OK = {cid: "OK" for cid in REGISTERED}


def _inc(check: str, sev: str = "P2", **evidence) -> dict:
    return {"invariant_id": check, "severity": sev, "evidence": evidence}


def test_status_list_is_one_constant() -> None:
    assert STATUSES == (
        "OK",
        "FINDING",
        "UNKNOWN",
        "NOT_JUDGED",
        "STALE",
        "NO_RUN",
        "NOT_WATCHED",
    )
    assert HEALTHY == "OK"


def test_fresh_run_shows_the_stored_status() -> None:
    for s in ("OK", "FINDING", "UNKNOWN", "NOT_JUDGED"):
        assert display_status(s, 10.0, 60, **KW) == s


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"watcher_enabled": False}, "NOT_WATCHED"),
        ({"check_enabled": False}, "NOT_WATCHED"),
        ({"alive": False}, "STALE"),
        ({"watcher_enabled": False, "alive": False}, "NOT_WATCHED"),
    ],
)
def test_ok_is_never_shown_when_nobody_is_looking(override, expected) -> None:
    assert display_status("OK", 10.0, 60, **{**KW, **override}) == expected


def test_run_older_than_three_intervals_is_stale() -> None:
    assert display_status("OK", 180.0, 60, **KW) == "OK"
    assert display_status("OK", 180.1, 60, **KW) == "STALE"
    assert display_status("FINDING", 500.0, 60, **KW) == "STALE"


def test_no_stored_run_is_no_run_and_dead_watcher_wins() -> None:
    assert display_status(None, None, 60, **KW) == "NO_RUN"
    assert display_status(None, None, 60, **{**KW, "alive": False}) == "STALE"


def test_unknown_stored_text_is_never_healthy() -> None:
    assert display_status("GREEN", 1.0, 60, **KW) == "UNKNOWN"


# --- segment tiles ----------------------------------------------------------------------------


def test_all_fresh_ok_makes_every_segment_ok() -> None:
    out = segment_summary(FRESH_OK, [], REGISTERED)
    assert list(out) == list(SEGMENTS)
    assert all(v["status"] == "OK" and v["open"] == 0 and v["checks"] >= 1 for v in out.values())
    assert out["Logs"]["checks"] == 6 and out["System"]["checks"] == 5


def test_p1_in_intraday_makes_only_intraday_action() -> None:
    inc = [_inc("orders.no_stop", "P1", segment="Intraday")]
    out = segment_summary(FRESH_OK, inc, REGISTERED)
    assert out["Intraday"] == {"status": "ACTION", "open": 1, "checks": out["Intraday"]["checks"]}
    assert out["Swing"]["status"] == "OK" and out["Options"]["status"] == "OK"
    assert out["System"]["status"] == "OK" and out["Logs"]["status"] == "OK"


def test_p1_with_unknown_segment_is_never_hidden() -> None:
    out = segment_summary(FRESH_OK, [_inc("money.loss_beyond_risk", "P1")], REGISTERED)
    assert [out[s]["status"] for s in TRIO] == ["ACTION"] * 3
    assert all(out[s]["open"] == 1 for s in TRIO)
    assert out["System"]["status"] == "OK"


def test_log_finding_makes_logs_finding() -> None:
    out = segment_summary(FRESH_OK, [_inc("logs.error_burst", "P2")], REGISTERED)
    assert out["Logs"]["status"] == "FINDING" and out["Logs"]["open"] == 1
    assert out["System"]["status"] == "OK"


def test_p1_wins_over_p2_in_the_same_segment() -> None:
    inc = [_inc("live.loop_dead", "P2"), _inc("live.loop_stale", "P1")]
    out = segment_summary(FRESH_OK, inc, REGISTERED)
    assert out["System"] == {"status": "ACTION", "open": 2, "checks": 5}


def test_evidence_may_arrive_as_json_text() -> None:
    inc = [{"invariant_id": "orders.no_stop", "severity": "P1", "evidence": '{"segment": "Swing"}'}]
    out = segment_summary(FRESH_OK, inc, REGISTERED)
    assert out["Swing"]["status"] == "ACTION" and out["Intraday"]["status"] == "OK"
    bad = [{"invariant_id": "orders.no_stop", "severity": "P1", "evidence": "not json"}]
    assert segment_summary(FRESH_OK, bad, REGISTERED)["Options"]["status"] == "ACTION"


def test_segment_without_a_registered_check_is_not_built() -> None:
    registered = [c for c in REGISTERED if not c.startswith("logs.")]
    out = segment_summary({c: "OK" for c in registered}, [], registered)
    assert out["Logs"] == {"status": "NOT_BUILT", "open": 0, "checks": 0}
    assert out["System"]["status"] == "OK"


@pytest.mark.parametrize("bad", ["NOT_WATCHED", "STALE", "NO_RUN", "UNKNOWN", "NOT_JUDGED"])
def test_one_check_not_fresh_ok_stops_the_segment_being_ok(bad) -> None:
    statuses = {**FRESH_OK, "live.loop_dead": bad}
    out = segment_summary(statuses, [], REGISTERED)
    assert out["System"]["status"] == bad
    assert out["Logs"]["status"] == "OK"


def test_dead_or_disabled_watcher_never_yields_ok() -> None:
    for state in ("STALE", "NOT_WATCHED"):
        out = segment_summary({c: state for c in REGISTERED}, [], REGISTERED)
        assert {v["status"] for v in out.values()} == {state}


def test_open_incident_beats_a_stale_status() -> None:
    statuses = {c: "STALE" for c in REGISTERED}
    out = segment_summary(statuses, [_inc("logs.broker_auth", "P3")], REGISTERED)
    assert out["Logs"]["status"] == "FINDING"


def _finding_run(check: str, findings: int | None, open_=(), muted=()) -> dict:
    return segment_summary(
        {**FRESH_OK, check: "FINDING"},
        list(open_),
        REGISTERED,
        muted_incidents=list(muted),
        check_findings={check: findings},
    )


def test_finding_run_with_an_active_mute_is_ok() -> None:
    out = _finding_run("logs.error_burst", 1, muted=[{"invariant_id": "logs.error_burst"}])
    assert out["Logs"] == {"status": "OK", "open": 0, "checks": 6}


@pytest.mark.parametrize("findings", [1, 0, None])
def test_finding_run_with_no_incident_rows_is_not_ok(findings) -> None:
    # The incident insert failed, or the user resolved it while the fault is still there.
    out = _finding_run("logs.error_burst", findings)
    assert out["Logs"] == {"status": "FINDING", "open": 0, "checks": 6}


def test_mute_of_another_check_does_not_account_for_this_one() -> None:
    out = _finding_run("logs.error_burst", 1, muted=[{"invariant_id": "logs.broker_auth"}])
    assert out["Logs"]["status"] == "FINDING"


def test_fewer_incidents_than_findings_is_not_ok() -> None:
    mute = {"invariant_id": "logs.error_burst"}
    assert _finding_run("logs.error_burst", 3, muted=[mute] * 2)["Logs"]["status"] == "FINDING"
    assert _finding_run("logs.error_burst", 3, muted=[mute] * 3)["Logs"]["status"] == "OK"


def test_without_a_findings_count_one_incident_accounts_for_the_run() -> None:
    mute = [{"invariant_id": "logs.error_burst"}]
    assert _finding_run("logs.error_burst", None, muted=mute)["Logs"]["status"] == "OK"


def test_finding_open_in_another_segment_leaves_this_one_ok() -> None:
    inc = [_inc("orders.no_stop", "P1", segment="Intraday")]
    out = _finding_run("orders.no_stop", 1, open_=inc)
    assert out["Intraday"]["status"] == "ACTION"
    assert out["Swing"]["status"] == "OK" and out["Options"]["status"] == "OK"


def test_open_plus_muted_account_together() -> None:
    inc = [_inc("orders.no_stop", "P2", segment="Intraday")]
    out = _finding_run("orders.no_stop", 2, open_=inc, muted=[{"invariant_id": "orders.no_stop"}])
    assert out["Intraday"]["status"] == "FINDING" and out["Swing"]["status"] == "OK"


def test_unaccounted_finding_marks_every_segment_of_its_check() -> None:
    out = _finding_run("orders.no_stop", 1)
    assert [out[s]["status"] for s in TRIO] == ["FINDING"] * 3
    assert out["System"]["status"] == "OK" and out["Logs"]["status"] == "OK"


def test_worst_non_green_status_is_shown() -> None:
    statuses = {**FRESH_OK, "live.loop_dead": "NOT_JUDGED", "live.loop_stale": "STALE"}
    assert segment_summary(statuses, [], REGISTERED)["System"]["status"] == "STALE"
    statuses["live.candles_stale"] = "UNKNOWN"
    assert segment_summary(statuses, [], REGISTERED)["System"]["status"] == "UNKNOWN"


def test_market_hours_checks_waiting_do_not_hold_a_tile_off_ok() -> None:
    statuses = {
        **FRESH_OK,
        "orders.unfilled": "NOT_JUDGED",
        "money.recon_stale_or_gaps": "NOT_JUDGED",
        "live.candles_stale": "NOT_JUDGED",
        "logs.broker_auth": "NOT_JUDGED",
    }
    out = segment_summary(statuses, [], REGISTERED)
    assert out["Swing"]["status"] == "OK" and out["Swing"]["waiting"] == 2
    assert out["System"]["status"] == "OK" and out["System"]["waiting"] == 1
    assert out["Logs"]["status"] == "OK" and out["Logs"]["waiting"] == 1
    assert "waiting" not in segment_summary(FRESH_OK, [], REGISTERED)["Swing"]


def test_a_waiting_check_does_not_hide_another_checks_problem() -> None:
    statuses = {**FRESH_OK, "live.candles_stale": "NOT_JUDGED", "live.loop_stale": "STALE"}
    assert segment_summary(statuses, [], REGISTERED)["System"]["status"] == "STALE"


def test_not_judged_from_a_check_that_is_not_market_hours_only_still_blocks_ok() -> None:
    statuses = {**FRESH_OK, "live.candles_stale": "NOT_JUDGED", "live.loop_dead": "NOT_JUDGED"}
    out = segment_summary(statuses, [], REGISTERED)
    assert out["System"]["status"] == "NOT_JUDGED"


def test_a_tile_with_every_check_waiting_is_not_ok() -> None:
    registered = sorted(MARKET_HOURS_ONLY)
    out = segment_summary(dict.fromkeys(registered, "NOT_JUDGED"), [], registered)
    assert out["Logs"]["status"] == "NOT_JUDGED"
