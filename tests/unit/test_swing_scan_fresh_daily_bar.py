"""Swing scan must judge TODAY's daily candle.

Root cause: the EOD OHLCV download and the swing scan were both scheduled at 16:00;
the download takes ~15 min, so the scan read the previous session's bar and every
swing signal was one session late.
"""

import pandas as pd


def _frame(last_ts: str) -> pd.DataFrame:
    idx = pd.DatetimeIndex([pd.Timestamp("2030-01-01", tz="UTC"), pd.Timestamp(last_ts)])
    return pd.DataFrame({"close": [1.0, 2.0]}, index=idx)


def test_utc_midnight_ist_bar_maps_to_its_ist_date() -> None:
    from src.orchestrator import _last_bar_date_ist

    # Bars are stored at 00:00 IST, i.e. 18:30 UTC on the previous calendar day.
    df = _frame("2030-01-06 18:30:00+00:00")
    assert str(_last_bar_date_ist(df)) == "2030-01-07"


def test_naive_index_uses_its_own_date() -> None:
    from src.orchestrator import _last_bar_date_ist

    df = pd.DataFrame({"close": [1.0]}, index=pd.DatetimeIndex([pd.Timestamp("2030-01-07")]))
    assert str(_last_bar_date_ist(df)) == "2030-01-07"
