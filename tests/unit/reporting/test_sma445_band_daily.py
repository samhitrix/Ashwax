"""SMA445 band daily Telegram payload + message (made-up symbols and prices)."""

from __future__ import annotations

from datetime import date

from src.notifications.events import EventKind, NotificationEvent
from src.notifications.formatter import format_event
from src.reporting.sma445_band_daily import build_payload

TODAY = date(2030, 3, 5)

REPORT = {
    "start": "2030-03-01",
    "last_bar": "2030-03-05",
    "rule": {"total_pct": 1.25},
    "benchmarks": {"nifty50": {"total_pct": 0.5}, "equal_weight_same_stocks": {"total_pct": 0.8}},
    "open_positions": [
        {
            "symbol": "AAA",
            "entry_date": "2030-03-04",
            "entry_px": 100.0,
            "last_close": 104.0,
            "exit_level_sma445_low": 80.0,
            "unrealised_pct": 4.0,
        },
        {
            "symbol": "BBB",
            "entry_date": "2030-03-05",
            "entry_px": 50.0,
            "last_close": 49.0,
            "exit_level_sma445_low": 40.0,
            "unrealised_pct": -2.0,
        },
    ],
    "trades": [
        {
            "symbol": "CCC",
            "entry_date": "2030-03-02",
            "entry_px": 10.0,
            "exit_date": "2030-03-05",
            "exit_px": 9.0,
            "reason": "band_exit",
            "ret_pct": -10.3,
        },
        {
            "symbol": "DDD",
            "entry_date": "2030-03-02",
            "entry_px": 10.0,
            "exit_date": "2030-03-03",
            "exit_px": 9.5,
            "reason": "band_exit",
            "ret_pct": -5.3,
        },
    ],
    "next_open_buys": ["EEE"],
    "next_open_sells": ["AAA"],
}


def test_payload_picks_todays_fills_only():
    p = build_payload(REPORT, TODAY)
    assert [x["symbol"] for x in p["bought_today"]] == ["BBB"]
    assert [x["symbol"] for x in p["closed_today"]] == ["CCC"]
    assert p["stale"] is False and p["rule_total_pct"] == 1.25 and p["ew_total_pct"] == 0.8


def test_payload_flags_stale_candles():
    assert build_payload(REPORT, date(2030, 3, 6))["stale"] is True


def test_message_shows_book_orders_and_paper_tag():
    ev = NotificationEvent(EventKind.SMA445_BAND_DAILY, True, payload=build_payload(REPORT, TODAY))
    text = format_event(ev)
    assert text.startswith("[PAPER]") and "SMA445 BAND BOOK" in text
    assert "+1.25%" in text and "Open 2/20" in text
    assert "Bought today" in text and "BBB" in text and "Sold today" in text and "CCC" in text
    assert "Buy at next open:</b> EEE" in text and "Sell at next open:</b> AAA" in text
    assert text.index("AAA +4.00%") < text.index("BBB -2.00%")  # best first


def test_empty_book_still_formats():
    empty = {"start": "2030-03-01", "last_bar": "2030-03-05", "rule": {"days": 1}, "benchmarks": {}}
    text = format_event(
        NotificationEvent(EventKind.SMA445_BAND_DAILY, True, payload=build_payload(empty, TODAY))
    )
    assert "Open 0/20" in text and "n/a" in text
