"""The dashboard shows no target for strategies whose stored target is a never-firing placeholder."""

from __future__ import annotations

import pytest
from src.api import server


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("llm_trader_vol_fade", True),  # far_target_pct = 50 placeholder
        ("llm_intraday_agent", False),  # real target
        ("", False),
        (None, False),
    ],
)
def test_target_is_placeholder(name: object, expected: bool) -> None:
    assert server._target_is_placeholder(name) is expected
