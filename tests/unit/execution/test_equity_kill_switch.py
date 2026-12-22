"""Equity kill switch request validation: only open agent trades, exact confirm text, in session."""

from __future__ import annotations

import pytest
from src.execution.equity_kill_switch import validate_request

OPEN = {"T-1", "T-2", "T-3"}


def test_valid_press_dedupes_and_keeps_order() -> None:
    assert validate_request(["T-2", "T-1", "T-2"], "EXIT", OPEN, in_session=True) == ["T-2", "T-1"]


@pytest.mark.parametrize("confirm", ["exit", "", None, "EXIT "])
def test_confirm_text_must_be_exact(confirm: object) -> None:
    with pytest.raises(ValueError, match="confirmation"):
        validate_request(["T-1"], confirm, OPEN, in_session=True)


def test_nothing_ticked_is_refused() -> None:
    with pytest.raises(ValueError, match="nothing ticked"):
        validate_request([], "EXIT", OPEN, in_session=True)


@pytest.mark.parametrize("ids", ["T-1", [1], None, [""]])
def test_ids_must_be_a_list_of_strings(ids: object) -> None:
    with pytest.raises(ValueError, match="list of trade ids"):
        validate_request(ids, "EXIT", OPEN, in_session=True)


def test_unknown_or_external_trade_is_refused_and_named() -> None:
    with pytest.raises(ValueError, match="T-9"):
        validate_request(["T-1", "T-9"], "EXIT", OPEN, in_session=True)


def test_refused_outside_the_session() -> None:
    with pytest.raises(ValueError, match="market is closed"):
        validate_request(["T-1"], "EXIT", OPEN, in_session=False)
