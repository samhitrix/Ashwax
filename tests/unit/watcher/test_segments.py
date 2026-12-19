"""Segments: which dashboard tile a check or a finding belongs to."""

from __future__ import annotations

import pytest
from src.watcher.checks import ALL_CHECKS
from src.watcher.segments import CHECK_SEGMENTS, SEGMENTS, segments_of_finding

TRIO = ("Swing", "Intraday", "Options")


def test_segment_names_and_order() -> None:
    assert SEGMENTS == ("Swing", "Intraday", "Options", "System", "Logs")


def test_check_segments_match_registered_checks_exactly() -> None:
    assert set(CHECK_SEGMENTS) == {c.id for c in ALL_CHECKS}


def test_check_segments_table() -> None:
    for cid, segs in CHECK_SEGMENTS.items():
        if cid == "orders.mis_past_flat_by":
            assert segs == ("Intraday",)
        elif cid == "orders.options_past_expiry":
            assert segs == ("Options",)
        elif cid.startswith(("orders.", "money.")):
            assert segs == TRIO
        elif cid.startswith("live."):
            assert segs == ("System",)
        else:
            assert cid.startswith("logs.") and segs == ("Logs",)


def test_finding_uses_its_own_segment_when_told() -> None:
    assert segments_of_finding("orders.no_stop", {"segment": "Intraday"}) == ("Intraday",)
    assert segments_of_finding("orders.duplicate_symbol", {"segment": ["Swing", "Intraday"]}) == (
        "Swing",
        "Intraday",
    )


@pytest.mark.parametrize("evidence", [{}, {"segment": None}, {"segment": "Mars"}, {"segment": []}])
def test_finding_without_a_usable_segment_counts_under_every_segment_of_its_check(evidence) -> None:
    assert segments_of_finding("money.pnl_mismatch", evidence) == TRIO
    assert segments_of_finding("logs.error_burst", evidence) == ("Logs",)


def test_finding_of_an_unknown_check_has_no_segment() -> None:
    assert segments_of_finding("orders.removed", {}) == ()
