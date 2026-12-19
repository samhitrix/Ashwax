"""WatcherNotifier: what is sent, when, and that a failure never loses or repeats an alert."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from src.watcher import __main__ as wmain
from src.watcher import notify as nmod
from src.watcher.config import load_watcher_config
from src.watcher.notify import (
    EVENT_CHECK_IDS,
    NotifyConfig,
    TelegramSender,
    WatcherNotifier,
)
from src.watcher.runner import make_context, run_check
from src.watcher.store import IncidentRow

IST = ZoneInfo("Asia/Kolkata")
TUE = datetime(2026, 1, 6, 11, 0, tzinfo=IST)  # a Tuesday
SAT = datetime(2026, 1, 10, 9, 5, tzinfo=IST)


def at(hh: int, mm: int, base: datetime = TUE) -> datetime:
    return base.replace(hour=hh, minute=mm)


NCFG = NotifyConfig(
    p2_batch_minutes=15,
    p3_digest_hhmm="15:50",
    reminder_hhmm="09:05",
    alive_hhmm="08:45",
    store_timeout_s=0.2,
)


@pytest.fixture(autouse=True)
def _weekday_calendar(monkeypatch):
    monkeypatch.setattr(nmod, "is_trading_day", lambda d: d.weekday() < 5)


def row(
    id_=1,
    sev="P1",
    mode="live",
    msg="LIVE TESTSYM has no stop",
    check_id="c1",
    notified=None,
    ack=None,
    key=None,
    lifecycle="OPEN",
) -> IncidentRow:
    return IncidentRow(
        id=id_,
        dedup_key=key or f"{check_id}:{mode}:{id_}",
        check_id=check_id,
        severity=sev,
        mode=mode,
        message=msg,
        created_at=TUE,
        last_seen=TUE,
        occurrences=1,
        notified_at=notified,
        acknowledged_at=ack,
        lifecycle=lifecycle,
    )


class FakeStore:
    """In-memory stand-in for IncidentStore's notifier-facing methods."""

    def __init__(self, rows=()):
        self.rows: list[IncidentRow] = list(rows)
        self.state: dict[str, str] = {}
        self.fail_mark = False
        self.fail_set_for: set[str] = set()
        self.fail_set_after: dict[str, int] = {}  # key -> successful writes allowed before failing
        self.fail_unsent_for: set[str] = set()
        self.hang_unsent = False
        self.marks: list[list[int]] = []

    async def unsent(self, severity):
        if self.hang_unsent:
            await asyncio.sleep(10)
        if severity in self.fail_unsent_for:
            raise RuntimeError("db gone")
        return [r for r in self.rows if r.severity == severity and r.notified_at is None]

    async def mark_notified(self, ids, now):
        if self.fail_mark:
            raise self.fail_mark if isinstance(self.fail_mark, BaseException) else RuntimeError("x")
        self.marks.append(list(ids))
        self.rows = [replace(r, notified_at=now) if r.id in ids else r for r in self.rows]

    async def open_rows(self):
        return list(self.rows)

    async def get_state(self, key):
        return self.state.get(key)

    async def set_state(self, key, value):
        if key in self.fail_set_for:
            raise RuntimeError("state write failed")
        if key in self.fail_set_after:
            if self.fail_set_after[key] <= 0:
                raise RuntimeError("state write failed")
            self.fail_set_after[key] -= 1
        self.state[key] = value


class Sender:
    def __init__(self, ok=True):
        self.ok = ok
        self.texts: list[str] = []

    async def __call__(self, text):
        self.texts.append(text)
        return self.ok


def make(store=None, sender=None, cfg=NCFG):
    store = store or FakeStore()
    sender = sender or Sender()
    return WatcherNotifier(store, sender, cfg), store, sender


# ---- P1 -----------------------------------------------------------------------------------


async def test_p1_sent_once_then_marked() -> None:
    n, store, sender = make(FakeStore([row(1)]))
    await n.flush(TUE, [], 30)
    assert len(sender.texts) == 1
    assert sender.texts[0].startswith("ASHWAX WATCHER")
    assert "LIVE TESTSYM has no stop" in sender.texts[0]
    assert store.marks == [[1]]
    await n.flush(TUE + timedelta(seconds=30), [], 30)
    assert len(sender.texts) == 1  # marked, so not repeated


async def test_p1_send_failure_retried_next_flush() -> None:
    n, store, sender = make(FakeStore([row(1)]), Sender(ok=False))
    await n.flush(TUE, [], 30)
    assert store.marks == []  # notified_at stays NULL
    sender.ok = True
    await n.flush(TUE + timedelta(seconds=30), [], 30)
    assert store.marks == [[1]]
    assert len(sender.texts) == 2


async def test_p1_burst_is_one_message_with_a_line_each() -> None:
    rows = [row(i, msg=f"SYSTEM loop _l{i} is dead", mode="system") for i in range(1, 14)]
    n, store, sender = make(FakeStore(rows))
    await n.flush(TUE, [], 30)
    assert len(sender.texts) == 1
    for i in range(1, 14):
        assert f"_l{i} is dead" in sender.texts[0]
    assert store.marks == [list(range(1, 14))]


async def test_long_message_stays_under_telegram_limit_and_says_how_many_more() -> None:
    rows = [row(i, msg="LIVE TESTSYM " + "x" * 400) for i in range(1, 60)]
    n, store, sender = make(FakeStore(rows))
    await n.flush(TUE, [], 30)
    text = sender.texts[0]
    assert len(text) <= 4096
    assert re.search(r"\+\d+ more on the Watcher page$", text)
    assert store.marks == [list(range(1, 60))]  # the hidden ones are on the Watcher page


async def test_html_special_characters_are_escaped_not_dropped() -> None:
    msg = "LIVE FAKECO <b>stop</b> & target 5 > 3"
    n, _store, sender = make(FakeStore([row(1, msg=msg)]))
    await n.flush(TUE, [], 30)
    text = sender.texts[0]
    assert "<" not in text and ">" not in text
    assert "&lt;b&gt;stop&lt;/b&gt; &amp; target 5 &gt; 3" in text


async def test_truncation_never_cuts_an_entity_in_half() -> None:
    n, _store, sender = make(FakeStore([row(1, msg="LIVE FAKECO " + "&" * 5000)]))
    await n.flush(TUE, [], 30)
    text = sender.texts[0]
    assert len(text) <= 4096
    assert re.findall(r"&(?!amp;|lt;|gt;)", text) == []


async def test_every_line_carries_its_label() -> None:
    rows = [
        row(1, mode="paper", msg="FAKECO paper trade stuck"),
        row(2, mode="live", msg="LIVE TESTSYM no stop"),
        row(3, mode="system", msg="loop dead"),
    ]
    n, _s, sender = make(FakeStore(rows))
    await n.flush(TUE, [], 30)
    lines = sender.texts[0].splitlines()[1:]
    assert [ln.split()[0] for ln in lines] == ["LIVE", "SYSTEM", "PAPER"]


# ---- P2 / P3 ------------------------------------------------------------------------------


async def test_p2_batched_every_15_minutes() -> None:
    store = FakeStore([row(1, "P2", "paper", "PAPER FAKECO late")])
    n, store, sender = make(store)
    await n.flush(at(11, 0), [], 30)
    assert len(sender.texts) == 1  # first batch goes at once
    store.rows.append(row(2, "P2", "paper", "PAPER FAKECO again"))
    await n.flush(at(11, 5), [], 30)
    assert len(sender.texts) == 1  # inside the 15 minutes
    await n.flush(at(11, 15), [], 30)
    assert len(sender.texts) == 2
    assert "again" in sender.texts[1] and "late" not in sender.texts[1]


async def test_p2_failed_send_does_not_start_the_15_minute_clock() -> None:
    n, store, sender = make(FakeStore([row(1, "P2", "paper", "PAPER FAKECO late")]), Sender(False))
    await n.flush(at(11, 0), [], 30)
    assert "last_p2_batch" not in store.state
    sender.ok = True
    await n.flush(at(11, 1), [], 30)
    assert len(sender.texts) == 2 and "last_p2_batch" in store.state


async def test_p3_digest_once_per_day_after_1550() -> None:
    n, store, sender = make(FakeStore([row(1, "P3", "system", "SYSTEM hygiene thing")]))
    await n.flush(at(15, 49), [], 30)
    assert sender.texts == []
    await n.flush(at(15, 50), [], 30)
    assert len(sender.texts) == 1 and "hygiene thing" in sender.texts[0]
    store.rows.append(row(2, "P3", "system", "SYSTEM another"))
    await n.flush(at(16, 30), [], 30)
    assert len(sender.texts) == 1  # one digest a day; the new one waits for tomorrow
    await n.flush(at(15, 50, TUE + timedelta(days=1)), [], 30)
    assert len(sender.texts) == 2 and "another" in sender.texts[1]


async def test_p3_empty_digest_sends_nothing_and_a_later_p3_still_goes_out() -> None:
    n, store, sender = make()
    await n.flush(at(15, 50), [], 30)
    assert sender.texts == [] and "last_p3_digest" not in store.state
    store.rows.append(row(1, "P3", "system", "SYSTEM opened at four"))
    await n.flush(at(16, 0), [], 30)
    assert len(sender.texts) == 1 and "opened at four" in sender.texts[0]


async def test_p3_failed_send_is_retried() -> None:
    n, store, sender = make(FakeStore([row(1, "P3", "system", "SYSTEM x")]), Sender(False))
    await n.flush(at(15, 50), [], 30)
    assert "last_p3_digest" not in store.state
    sender.ok = True
    await n.flush(at(15, 51), [], 30)
    assert len(sender.texts) == 2 and "last_p3_digest" in store.state


async def test_no_p3_digest_on_a_non_trading_day() -> None:
    n, _s, sender = make(FakeStore([row(1, "P3", "system", "SYSTEM x")]))
    await n.flush(at(16, 0, SAT), [], 30)
    assert sender.texts == []


# ---- restart, reminder, alive -------------------------------------------------------------


async def test_restart_with_open_notified_incident_sends_nothing() -> None:
    store = FakeStore([row(1, notified=TUE - timedelta(hours=2))])
    n, store, sender = make(store)  # a brand new notifier = a restarted watcher
    await n.flush(TUE, [], 30)
    assert sender.texts == []


async def test_alive_and_reminder_once_per_day() -> None:
    old = TUE - timedelta(days=1)
    store = FakeStore(
        [
            row(1, "P1", notified=old),
            row(2, "P2", "paper", "PAPER FAKECO late", notified=old),
            row(3, "P2", "paper", "PAPER FAKECO acked", notified=old, ack=old),
            row(4, "P3", "system", "SYSTEM hygiene", notified=old),
        ]
    )
    n, store, sender = make(store)
    await n.flush(at(8, 45), [], 31)
    assert sender.texts == ["ASHWAX WATCHER\nSYSTEM Watcher alive: 31 checks, 4 open"]
    await n.flush(at(8, 46), [], 31)
    assert len(sender.texts) == 1
    await n.flush(at(9, 5), [], 31)
    assert len(sender.texts) == 2
    rem = sender.texts[1]
    assert "TESTSYM has no stop" in rem and "FAKECO late" in rem
    assert "acked" not in rem and "hygiene" not in rem
    await n.flush(at(9, 6), [], 31)
    assert len(sender.texts) == 2


async def test_reminder_lists_every_open_unacknowledged_incident_even_if_notified_today() -> None:
    store = FakeStore(
        [
            row(1, notified=at(8, 50)),
            row(2, "P2", "paper", "PAPER FAKECO late", notified=at(8, 55)),
            row(3, "P2", "paper", "PAPER FAKECO acked", notified=at(8, 50), ack=at(8, 51)),
        ]
    )
    store.state["last_alive"] = TUE.date().isoformat()  # isolate the reminder from the alive
    n, _s, sender = make(store)
    await n.flush(at(9, 5), [], 30)
    assert len(sender.texts) == 1
    assert "TESTSYM has no stop" in sender.texts[0] and "FAKECO late" in sender.texts[0]
    assert "acked" not in sender.texts[0]


async def test_empty_reminder_sends_nothing() -> None:
    store = FakeStore()
    store.state["last_alive"] = TUE.date().isoformat()
    n, store, sender = make(store)
    await n.flush(at(9, 5), [], 30)
    assert sender.texts == [] and "last_reminder" not in store.state


async def test_late_start_does_not_send_morning_messages() -> None:
    old = TUE - timedelta(days=1)
    n, _s, sender = make(FakeStore([row(1, notified=old)]))
    await n.flush(at(14, 0), [], 30)
    assert sender.texts == []
    assert nmod.CATCHUP_WINDOW_MIN == 60


async def test_restart_shortly_after_alive_time_still_sends_alive() -> None:
    n, _s, sender = make()
    await n.flush(at(9, 40), [], 30)
    assert len(sender.texts) == 1
    n2, _s2, sender2 = make()
    await n2.flush(at(9, 46), [], 30)
    assert sender2.texts == []


async def test_alive_and_reminder_not_on_a_non_trading_day() -> None:
    n, _s, sender = make(FakeStore([row(1, notified=SAT - timedelta(days=3))]))
    await n.flush(at(8, 45, SAT), [], 30)
    await n.flush(at(9, 5, SAT), [], 30)
    assert sender.texts == []


async def test_alive_failed_send_is_retried() -> None:
    n, store, sender = make(sender=Sender(False))
    await n.flush(at(8, 45), [], 30)
    assert "last_alive" not in store.state
    sender.ok = True
    await n.flush(at(8, 46), [], 30)
    assert len(sender.texts) == 2 and "last_alive" in store.state


# ---- CLEARED ------------------------------------------------------------------------------


async def test_cleared_only_for_a_p1_that_was_notified() -> None:
    n, _s, sender = make()
    await n.flush(TUE, [row(1, notified=TUE)], 30)
    assert len(sender.texts) == 1
    assert "CLEARED" in sender.texts[0] and "LIVE TESTSYM has no stop" in sender.texts[0]
    n2, _s2, sender2 = make()
    await n2.flush(TUE, [row(2, notified=None), row(3, "P2", notified=TUE)], 30)
    assert sender2.texts == []  # never sent, or not a P1


@pytest.mark.parametrize("check_id", sorted(EVENT_CHECK_IDS))
async def test_event_checks_resolve_silently(check_id) -> None:
    n, _s, sender = make()
    await n.flush(TUE, [row(1, notified=TUE, check_id=check_id)], 30)
    assert sender.texts == []


def test_event_check_list_is_the_four_aging_checks() -> None:
    assert {
        "money.closed_missing_pnl",
        "money.pnl_mismatch",
        "money.fill_outside_bar",
        "money.loss_beyond_risk",
    } == EVENT_CHECK_IDS


async def test_cleared_counts_a_p1_sent_but_not_marked() -> None:
    store = FakeStore([row(1)])
    store.fail_mark = True
    n, store, sender = make(store)
    await n.flush(TUE, [], 30)  # sent, mark failed
    store.rows = []  # the incident resolves
    await n.flush(TUE, [row(1, notified=None)], 30)  # DB never saw the send
    assert any("CLEARED" in t for t in sender.texts)


async def test_cleared_failed_send_survives_a_restart_and_is_sent_once() -> None:
    store = FakeStore()
    n, store, sender = make(store, Sender(False))
    await n.flush(TUE, [row(1, notified=TUE), row(2, notified=TUE, msg="LIVE FAKECO x")], 30)
    assert len(json.loads(store.state["cleared_queue"])) == 2
    sender2 = Sender()
    n2 = WatcherNotifier(store, sender2, NCFG)  # restart; nothing newly resolved
    await n2.flush(TUE + timedelta(seconds=30), [], 30)
    assert len(sender2.texts) == 1  # several rows, one message
    assert "TESTSYM has no stop" in sender2.texts[0] and "FAKECO x" in sender2.texts[0]
    assert json.loads(store.state["cleared_queue"]) == []
    await n2.flush(TUE + timedelta(seconds=60), [], 30)
    assert len(sender2.texts) == 1


async def test_cleared_corrupt_queue_is_logged_not_fatal() -> None:
    store = FakeStore()
    store.state["cleared_queue"] = "{not json"
    n, store, sender = make(store)
    await n.flush(TUE, [row(1, notified=TUE)], 30)
    assert len(sender.texts) == 1
    assert json.loads(store.state["cleared_queue"]) == []


async def test_cleared_state_write_failure_keeps_rows_for_next_flush() -> None:
    store = FakeStore()
    store.fail_set_for = {"cleared_queue"}
    n, store, sender = make(store)
    await n.flush(TUE, [row(1, notified=TUE)], 30)
    assert sender.texts == []  # not sent until it is safely queued
    store.fail_set_for = set()
    await n.flush(TUE + timedelta(seconds=30), [], 30)
    assert len(sender.texts) == 1


async def test_cleared_sent_but_queue_not_emptied_is_not_resent() -> None:
    store = FakeStore()
    store.fail_set_after = {"cleared_queue": 1}  # queueing works, emptying the queue fails
    n, store, sender = make(store)
    await n.flush(TUE, [row(1, notified=TUE)], 30)
    assert len(sender.texts) == 1
    assert len(json.loads(store.state["cleared_queue"])) == 1  # still queued in the DB
    await n.flush(TUE + timedelta(seconds=30), [], 30)
    assert len(sender.texts) == 1


# ---- failure isolation --------------------------------------------------------------------


async def test_one_failing_section_does_not_block_the_others() -> None:
    store = FakeStore([row(1, "P1"), row(2, "P2", "paper", "PAPER FAKECO late")])
    store.fail_unsent_for = {"P2"}
    n, store, sender = make(store)
    await n.flush(TUE, [], 30)  # must not raise
    assert len(sender.texts) == 1 and "TESTSYM" in sender.texts[0]


async def test_store_timeout_propagates_for_the_wedged_pool_path() -> None:
    store = FakeStore()
    store.hang_unsent = True
    n, _s, _sender = make(store)
    with pytest.raises(TimeoutError):
        await n.flush(TUE, [], 30)


async def test_cancellation_propagates() -> None:
    store = FakeStore()
    store.hang_unsent = True
    n, _s, _sender = make(store, cfg=replace(NCFG, store_timeout_s=30))
    task = asyncio.create_task(n.flush(TUE, [], 30))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_sender_that_raises_counts_as_failed() -> None:
    async def boom(_t):
        raise RuntimeError("socket")

    n, store, _s = make(FakeStore([row(1)]), boom)
    await n.flush(TUE, [], 30)
    assert store.marks == []


async def test_a_hanging_send_is_bounded(monkeypatch) -> None:
    monkeypatch.setattr(nmod, "SEND_TIMEOUT_S", 0.05)

    async def hang(_t):
        await asyncio.sleep(10)
        return True

    n, store, _s = make(FakeStore([row(1)]), hang)
    await asyncio.wait_for(n.flush(TUE, [], 30), timeout=2)
    assert store.marks == []


async def test_after_a_slow_failed_send_the_rest_of_the_flush_is_skipped(monkeypatch) -> None:
    monkeypatch.setattr(nmod, "SLOW_FAIL_S", 0.0)  # any failure counts as slow
    store = FakeStore([row(1, "P1"), row(2, "P2", "paper", "PAPER FAKECO late")])
    n, store, sender = make(store, Sender(False))
    await n.flush(TUE, [], 30)
    assert len(sender.texts) == 1  # P1 tried, P2 not tried this tick
    sender.ok = True
    await n.flush(TUE + timedelta(seconds=30), [], 30)
    assert len(sender.texts) == 3  # next tick: both go


async def test_mark_failure_after_send_is_not_resent_every_tick() -> None:
    store = FakeStore([row(1)])
    store.fail_mark = True
    n, store, sender = make(store)
    await n.flush(TUE, [], 30)
    await n.flush(TUE + timedelta(seconds=30), [], 30)
    await n.flush(TUE + timedelta(seconds=60), [], 30)
    assert len(sender.texts) == 1
    store.fail_mark = False
    await n.flush(TUE + timedelta(seconds=90), [], 30)
    assert len(sender.texts) == 1 and store.marks == [[1]]  # only the marking was retried


# ---- UNKNOWN is alerted -------------------------------------------------------------------


class _Boom:
    id = "orders.test"
    group = "orders"
    interval_s = 60

    async def fetch(self, db, ctx):
        raise RuntimeError("relation missing")

    def evaluate(self, data, ctx):
        return []


async def test_unknown_check_becomes_a_p2_system_incident_that_is_sent() -> None:
    result = await run_check(_Boom(), object(), make_context(TUE, {}), 5)
    assert result.status == "UNKNOWN"
    captured = []

    class Capture(FakeStore):
        async def upsert(self, f, now):
            captured.append(f)
            self.rows.append(
                row(
                    1, f.severity, f.mode, f.message, check_id=f.check_id
                )  # as upsert would store it
            )
            return "opened"

        async def resolve_absent(self, r, now, n):
            return []

        async def record_run(self, r, now):
            pass

        async def heartbeat(self, now):
            pass

    store = Capture()
    cfg = load_watcher_config()
    assert await wmain._persist(store, [result], cfg, TUE) == []
    assert [(f.severity, f.mode) for f in captured] == [("P2", "system")]
    n, _s, sender = make(store)
    await n.flush(TUE, [], 30)
    assert len(sender.texts) == 1
    assert "SYSTEM check orders.test cannot run: relation missing" in sender.texts[0]


# ---- config, sender, wiring ---------------------------------------------------------------


def test_notify_config_from_the_real_watcher_json() -> None:
    cfg = load_watcher_config()
    nc = NotifyConfig.from_dict(cfg.notify, cfg.check_timeout_s)
    assert nc.p2_batch_minutes == 15 and nc.p3_digest_hhmm == "15:50"


def test_notify_config_rejects_a_missing_or_bad_value() -> None:
    with pytest.raises(ValueError):
        NotifyConfig.from_dict({}, 20)
    with pytest.raises(ValueError):
        NotifyConfig.from_dict(
            {
                "p2_batch_minutes": 15,
                "p3_digest_hhmm": "25:99",
                "reminder_hhmm": "09:05",
                "alive_hhmm": "08:45",
            },
            20,
        )


async def test_sender_closes_the_transport_session() -> None:
    closed = []

    class T:
        async def send(self, text):
            return True, ""

        async def aclose(self):
            closed.append(True)

    s = TelegramSender(T())
    assert await s("hi") is True
    await s.aclose()
    assert closed == [True]


async def test_sender_without_credentials_never_sends() -> None:
    s = TelegramSender(None)
    assert await s("hi") is False
    await s.aclose()


class _LoopStore(FakeStore):
    """Adds the write-side methods run_loop needs."""

    def __init__(self, rows=(), resolved=(), record_error=None):
        super().__init__(rows)
        self.resolved = list(resolved)
        self.record_error = record_error
        self.closed = False

    async def upsert(self, f, now):
        return "opened"

    async def resolve_absent(self, r, now, n):
        out, self.resolved = self.resolved, []
        return out

    async def record_run(self, r, now):
        if self.record_error:
            raise self.record_error

    async def heartbeat(self, now):
        pass

    async def close(self):
        self.closed = True


class _OkDB:
    async def fetch(self, sql, *args):
        return []


class _Chk:
    id = "c1"
    group = "g"
    interval_s = 0

    async def fetch(self, db, ctx):
        return {}

    def evaluate(self, data, ctx):
        return []


class _FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return TUE.astimezone(tz) if tz else TUE


@pytest.fixture(autouse=True)
def _fixed_loop_clock(monkeypatch):
    monkeypatch.setattr(wmain, "datetime", _FixedClock)


async def _run(stores, send, ticks=1):
    cfg = load_watcher_config()
    it = iter(stores)

    async def connect():
        return _OkDB()

    async def connect_store():
        return next(it)

    async def sleep(_s):
        pass

    await wmain.run_loop(
        cfg,
        connect=connect,
        connect_store=connect_store,
        send=send,
        checks=[_Chk()],
        sleep=sleep,
        max_ticks=ticks,
    )


async def test_run_loop_flushes_unsent_p1_through_the_notifier() -> None:
    sender = Sender()
    await _run([_LoopStore([row(1)])], sender)
    assert sender.texts[0].startswith("ASHWAX WATCHER P1") and "TESTSYM" in sender.texts[0]


async def test_run_loop_hands_resolved_rows_to_the_notifier_even_if_a_later_write_fails() -> None:
    sender = Sender()
    store = _LoopStore(resolved=[row(1, notified=TUE)], record_error=RuntimeError("disk"))
    await _run([store], sender)
    assert any("CLEARED" in t for t in sender.texts)


async def test_run_loop_keeps_resolved_rows_when_the_pool_is_wedged() -> None:
    sender = Sender()
    wedged = _LoopStore(resolved=[row(1, notified=TUE)], record_error=TimeoutError())
    fresh = _LoopStore()
    await _run([wedged, fresh], sender, ticks=2)
    assert wedged.closed is True
    assert any("CLEARED" in t for t in sender.texts)  # delivered via the new pool next tick


async def test_run_loop_skips_flush_when_the_store_is_unavailable() -> None:
    sender = Sender()

    async def connect():
        return _OkDB()

    async def connect_store():
        raise OSError("refused")

    async def sleep(_s):
        pass

    await wmain.run_loop(
        load_watcher_config(),
        connect=connect,
        connect_store=connect_store,
        send=sender,
        checks=[_Chk()],
        sleep=sleep,
        max_ticks=1,
    )
    assert sender.texts == []


async def test_run_loop_closes_the_sender_on_shutdown() -> None:
    closed = []

    class S(Sender):
        async def aclose(self):
            closed.append(True)

    await _run([_LoopStore()], S())
    assert closed == [True]


async def test_dry_run_sends_nothing(monkeypatch, capsys) -> None:
    def boom():
        raise AssertionError("dry-run must not build a sender")

    monkeypatch.setattr(wmain, "make_send", boom)

    async def connect():
        return _OkDB()

    monkeypatch.setattr(wmain, "_connect", connect)
    monkeypatch.setattr(wmain, "ALL_CHECKS", [_Chk()])
    assert await wmain._dry_run(load_watcher_config()) == 0


# ---- fix round 1 --------------------------------------------------------------------------


async def test_stale_cleared_is_dropped_when_the_fault_has_reopened() -> None:
    key = "live.engine_heartbeat:system:engine:heartbeat"
    store = FakeStore()
    n, store, sender = make(store, Sender(False))
    old = row(1, mode="system", msg="SYSTEM engine heartbeat is old", notified=TUE, key=key)
    await n.flush(TUE, [old], 30)  # resolved while Telegram is down: CLEARED queued
    assert len(json.loads(store.state["cleared_queue"])) == 1
    sender.ok = True
    store.rows = [row(2, mode="system", msg="SYSTEM engine heartbeat is old", key=key)]  # reopened
    await n.flush(TUE + timedelta(seconds=30), [], 30)
    assert len(sender.texts) == 2  # the failed CLEARED attempt, then the new P1 only
    assert "P1" in sender.texts[1] and "CLEARED" not in sender.texts[1]
    assert json.loads(store.state["cleared_queue"]) == []


async def test_cleared_waits_when_open_rows_cannot_be_read() -> None:
    store = FakeStore()
    n, store, sender = make(store)

    async def boom():
        raise RuntimeError("read failed")

    store.open_rows = boom
    await n.flush(TUE, [row(1, notified=TUE)], 30)
    assert sender.texts == []
    assert len(json.loads(store.state["cleared_queue"])) == 1  # still queued
    del store.open_rows
    await n.flush(TUE + timedelta(seconds=30), [], 30)
    assert len(sender.texts) == 1 and "CLEARED" in sender.texts[0]


async def test_state_write_failure_after_a_good_send_does_not_repeat_the_message() -> None:
    store = FakeStore()
    store.fail_set_for = {"last_alive", "last_reminder", "last_p3_digest", "last_p2_batch"}
    store.rows = [row(1, "P2", "paper", "PAPER FAKECO late", notified=TUE - timedelta(days=1))]
    n, store, sender = make(store)
    t = at(8, 45)
    while t < at(9, 45):  # an hour of 30 s ticks
        await n.flush(t, [], 30)
        t += timedelta(seconds=30)
    alive = [x for x in sender.texts if "Watcher alive" in x]
    reminder = [x for x in sender.texts if "still open" in x]
    assert len(alive) == 1 and len(reminder) == 1
    store.fail_set_for = set()  # the write is retried once the store recovers
    await n.flush(t, [], 30)
    assert store.state["last_alive"] == TUE.date().isoformat()


async def test_p2_state_write_failure_does_not_resend_the_batch() -> None:
    store = FakeStore([row(1, "P2", "paper", "PAPER FAKECO late")])
    store.fail_set_for = {"last_p2_batch"}
    store.fail_mark = True  # also: marking fails, so the row stays unsent in the DB
    n, store, sender = make(store)
    for k in range(5):
        await n.flush(at(11, 0) + timedelta(minutes=20 * k), [], 30)
    assert len(sender.texts) == 1


async def test_p1_queue_is_written_before_the_p1_send() -> None:
    store = FakeStore([row(5)])
    seen: list[str | None] = []

    async def send(text):
        seen.append(store.state.get("cleared_queue"))
        return True

    n, store, _s = make(store, send)
    await n.flush(TUE, [row(1, notified=TUE, msg="LIVE FAKECO x")], 30)
    assert seen and seen[0] and len(json.loads(seen[0])) == 1  # queued before any send
    assert json.loads(store.state["cleared_queue"]) == []  # and delivered after the P1


async def test_flush_has_a_total_send_time_budget_and_p1_goes_first(monkeypatch) -> None:
    monkeypatch.setattr(nmod, "FLUSH_BUDGET_S", 0.25)

    async def slow(text):
        await asyncio.sleep(0.1)
        sent.append(text)
        return True

    sent: list[str] = []
    store = FakeStore(
        [
            row(1, "P1"),
            row(2, "P2", "paper", "PAPER FAKECO late"),
            row(3, "P3", "system", "SYSTEM x"),
        ]
    )
    n, store, _s = make(store, slow)
    await n.flush(at(15, 50), [], 30)
    assert len(sent) == 2 and "P1" in sent[0] and "P2" in sent[1]  # P3 hit the budget: next tick
    monkeypatch.setattr(nmod, "FLUSH_BUDGET_S", 5.0)
    await n.flush(at(15, 51), [], 30)
    assert len(sent) == 3 and "P3" in sent[2]


async def test_digest_state_is_recorded_before_marking_so_a_mark_failure_cannot_repeat_it() -> None:
    store = FakeStore([row(1, "P3", "system", "SYSTEM x")])
    store.fail_mark = TimeoutError()  # a wedged writer pool
    n, store, sender = make(store)
    with pytest.raises(TimeoutError):
        await n.flush(at(15, 50), [], 30)
    assert store.state["last_p3_digest"] == TUE.date().isoformat()
    n2 = WatcherNotifier(store, sender, NCFG)  # restart: the row is still unsent in the DB
    await n2.flush(at(15, 51), [], 30)
    assert len(sender.texts) == 1


async def test_new_rows_are_sent_before_old_marks_are_retried() -> None:
    store = FakeStore([row(1)])
    store.fail_mark = True
    n, store, sender = make(store)
    await n.flush(TUE, [], 30)  # row 1 sent, mark failed
    store.fail_mark = False
    store.rows.append(row(2, msg="LIVE FAKECO second"))
    at_send: list[int] = []

    async def send(text):
        at_send.append(len(store.marks))
        return True

    n._send = send
    await n.flush(TUE + timedelta(seconds=30), [], 30)
    assert at_send == [0]  # the new message went out before any mark was retried
    assert sorted(i for m in store.marks for i in m) == [1, 2]


async def test_newlines_and_runs_of_spaces_in_a_message_are_collapsed() -> None:
    n, _s, sender = make(FakeStore([row(1, msg="LIVE FAKECO line one\n\n   line   two\t!")]))
    await n.flush(TUE, [], 30)
    assert sender.texts[0].splitlines()[1] == "LIVE FAKECO line one line two !"


async def test_live_lines_come_first_then_system_then_paper() -> None:
    rows = [
        row(1, mode="paper", msg="FAKECO paper"),
        row(2, mode="system", msg="loop sys"),
        row(3, mode="live", msg="TESTSYM live"),
    ]
    n, _s, sender = make(FakeStore(rows))
    await n.flush(TUE, [], 30)
    assert [ln.split()[0] for ln in sender.texts[0].splitlines()[1:]] == ["LIVE", "SYSTEM", "PAPER"]


async def test_more_line_never_hides_a_live_incident_behind_paper_ones() -> None:
    rows = [row(i, mode="paper", msg="PAPER FAKECO " + "x" * 300) for i in range(1, 40)]
    rows.append(row(99, mode="live", msg="LIVE TESTSYM the one that matters"))
    n, _s, sender = make(FakeStore(rows))
    await n.flush(TUE, [], 30)
    assert "the one that matters" in sender.texts[0]
    assert re.search(r"\+\d+ more on the Watcher page$", sender.texts[0])


async def test_p1_that_reopens_with_a_new_id_is_sent_again() -> None:
    key = "orders.no_stop:live:trades#9"
    store = FakeStore([row(1, notified=TUE, key=key)])
    n, store, sender = make(store)
    await n.flush(TUE, [], 30)
    assert sender.texts == []  # notified and open: quiet
    store.rows = [row(2, key=key)]  # resolved, then reopened as a new row
    await n.flush(TUE + timedelta(seconds=30), [], 30)
    assert len(sender.texts) == 1 and store.marks == [[2]]


async def test_notified_p2_that_escalates_to_p1_is_sent_again_as_p1() -> None:
    store = FakeStore([row(1, "P2", "paper", "PAPER FAKECO late")])
    n, store, sender = make(store)
    await n.flush(at(11, 0), [], 30)
    assert "P2" in sender.texts[0]
    # upsert escalation: same id, severity raised, notified_at cleared
    store.rows = [replace(store.rows[0], severity="P1", notified_at=None)]
    await n.flush(at(11, 1), [], 30)
    assert len(sender.texts) == 2 and "P1" in sender.texts[1]


async def test_direct_system_alerts_are_truncated_before_escaping() -> None:
    sent: list[str] = []

    async def send(t):
        sent.append(t)
        return True

    async def connect():
        raise RuntimeError("&" * 5000)

    async def sleep(_s):
        pass

    await wmain.run_loop(
        load_watcher_config(),
        connect=connect,
        connect_store=None,
        send=send,
        checks=[],
        sleep=sleep,
        max_ticks=3,
    )
    assert len(sent) == 1 and len(sent[0]) < 1500
    assert re.findall(r"&(?!amp;|lt;|gt;)", sent[0]) == []
    assert sent[0].startswith("ASHWAX WATCHER SYSTEM")


# ---- not-judged resolves are silent ------------------------------------------------------


async def test_persist_does_not_hand_unjudged_resolved_rows_to_the_notifier() -> None:
    from src.watcher.types import CheckResult

    class S(_LoopStore):
        async def resolve_absent(self, r, now, n):
            return [row(1, notified=TUE)]

    cfg = load_watcher_config()
    for judged, expected in ((True, 1), (False, 0)):
        out: list = []
        res = CheckResult("c1", "g", "OK", [], 5, judged=judged)
        await wmain._persist(S(), [res], cfg, TUE, out)
        assert len(out) == expected


def _ro_db(state):
    """ReadDB for a real LoopDead run: tick counted by the SELECT 1 probe."""
    from src.watcher.checks import liveness as lv

    class DB:
        async def fetch(self, sql, *args):
            if sql == "SELECT 1":
                state["tick"] += 1
                return []
            if "FROM engine_heartbeats" in sql:
                age = 10 if state["tick"] <= 1 or not state["engine_dead"] else 5000
                return [
                    {
                        "engine_name": "orchestrator",
                        "pid": 77,
                        "last_beat": TUE - timedelta(seconds=age),
                    }
                ]
            if "FROM loop_status" in sql:
                if state["tick"] <= 1 or not state["recovered"]:
                    return [
                        {
                            "loop_name": "_crm_loop",
                            "state": "CRASHED",
                            "started_at": TUE,
                            "last_tick": TUE,
                            "ticks": 5,
                            "last_error": "boom",
                            "pid": 77,
                            "updated_at": TUE,
                        }
                    ]
                return []
            return []

    assert lv  # the real check is used below
    return DB()


class _SemStore(FakeStore):
    """Minimal real semantics: upsert opens, resolve_absent counts clean runs."""

    def __init__(self):
        super().__init__()
        self.next_id = 1
        self.absent: dict[str, int] = {}

    async def upsert(self, f, now):
        for r in self.rows:
            if r.dedup_key == f.dedup_key:
                self.absent[f.dedup_key] = 0
                return "seen"
        self.rows.append(
            row(self.next_id, f.severity, f.mode, f.message, check_id=f.check_id, key=f.dedup_key)
        )
        self.next_id += 1
        return "opened"

    async def resolve_absent(self, result, now, n):
        if result.status == "UNKNOWN":
            return []
        present = {f.dedup_key for f in result.findings}
        out = []
        for r in list(self.rows):
            if r.check_id != result.check_id or r.dedup_key in present:
                continue
            self.absent[r.dedup_key] = self.absent.get(r.dedup_key, 0) + 1
            if self.absent[r.dedup_key] >= n:
                self.rows.remove(r)
                out.append(r)
        return out

    async def record_run(self, r, now):
        pass

    async def heartbeat(self, now):
        pass

    async def close(self):
        pass


async def _loop_dead_run(engine_dead: bool):
    from src.watcher.checks.liveness import LoopDead

    class Always(LoopDead):
        interval_s = 0

    state = {"tick": 0, "engine_dead": engine_dead, "recovered": True}
    store = _SemStore()
    sender = Sender()

    async def connect():
        return _ro_db(state)

    async def connect_store():
        return store

    async def sleep(_s):
        pass

    await wmain.run_loop(
        load_watcher_config(),
        connect=connect,
        connect_store=connect_store,
        send=sender,
        checks=[Always()],
        sleep=sleep,
        max_ticks=4,
    )
    return sender


async def test_loop_p1_then_engine_dies_resolves_without_a_cleared() -> None:
    sender = await _loop_dead_run(engine_dead=True)
    assert any("P1" in t and "_crm_loop" in t for t in sender.texts)  # the alert went out
    assert not any("CLEARED" in t for t in sender.texts)


async def test_loop_p1_then_loop_recovers_sends_a_cleared() -> None:
    sender = await _loop_dead_run(engine_dead=False)
    assert any("P1" in t for t in sender.texts)
    assert any("CLEARED" in t and "_crm_loop" in t for t in sender.texts)


# ---- incidents that opened and resolved before anything was sent ---------------------------


async def test_p3_that_resolved_before_the_digest_is_in_it_once_marked_already_cleared() -> None:
    r = row(1, "P3", "system", "SYSTEM new kind of error: fake sig", lifecycle="RESOLVED")
    n, store, sender = make(FakeStore([r]))
    await n.flush(at(10, 4), [r], 30)  # resolved at 10:04: P3 waits for the digest
    await n.flush(at(10, 30), [], 30)
    assert sender.texts == []
    await n.flush(at(15, 50), [], 30)
    assert len(sender.texts) == 1
    assert "daily digest" in sender.texts[0] and "fake sig" in sender.texts[0]
    assert "(already cleared)" in sender.texts[0] and "CLEARED" not in sender.texts[0]
    assert store.marks == [[1]]
    await n.flush(at(15, 55), [], 30)  # later ticks: nothing more
    n2 = WatcherNotifier(store, sender, NCFG)  # restart: the row is marked in the DB
    await n2.flush(at(16, 0), [], 30)
    assert len(sender.texts) == 1


async def test_p2_that_resolved_before_the_batch_is_sent_once_without_a_cleared() -> None:
    r = row(2, "P2", "system", "SYSTEM same error repeated 40 times", lifecycle="RESOLVED")
    n, store, sender = make(FakeStore([r]))
    await n.flush(at(10, 20), [r], 30)
    assert len(sender.texts) == 1 and "already cleared" in sender.texts[0]
    assert "CLEARED" not in sender.texts[0]
    await n.flush(at(10, 50), [], 30)
    assert len(sender.texts) == 1


async def test_p1_that_resolved_unsent_is_announced_once_and_gets_no_cleared() -> None:
    r = row(3, "P1", "live", "LIVE TESTSYM has no stop", lifecycle="RESOLVED")
    n, store, sender = make(FakeStore([r]))
    await n.flush(at(10, 20), [r], 30)
    assert len(sender.texts) == 1 and "already cleared" in sender.texts[0]
    assert "CLEARED" not in sender.texts[0]
    assert store.marks == [[3]]


class _QuietStore(FakeStore):
    """Models the real store: RESOLVED rows stay, ``unsent`` returns OPEN rows and RESOLVED
    unnotified ones, and a run that was not judged closes its rows already marked notified."""

    def __init__(self):
        super().__init__()
        self.next_id = 1

    async def upsert(self, f, now):
        self.rows.append(
            row(self.next_id, f.severity, f.mode, f.message, check_id=f.check_id, key=f.dedup_key)
        )
        self.next_id += 1
        return "opened"

    async def resolve_absent(self, result, now, n):
        out = []
        for r in list(self.rows):
            if r.check_id == result.check_id and r.lifecycle == "OPEN":
                quiet = not result.judged
                closed = replace(
                    r, lifecycle="RESOLVED", notified_at=now if quiet else r.notified_at
                )
                self.rows[self.rows.index(r)] = closed
                out.append(closed)
        return out

    async def unsent(self, severity):
        return [r for r in self.rows if r.severity == severity and r.notified_at is None]

    async def record_run(self, r, now):
        pass

    async def heartbeat(self, now):
        pass


async def _open_then_close(judged: bool):
    from src.watcher.types import CheckResult, Finding

    store = _QuietStore()
    sender = Sender()
    n = WatcherNotifier(store, sender, NCFG)
    fnd = Finding("fake.check", "P2", "system", "log:fake", "SYSTEM fake token problem", {})
    cfg = load_watcher_config()
    now = at(15, 35)
    await store.upsert(fnd, now)
    resolved: list[IncidentRow] = []
    run = CheckResult("fake.check", "g", "OK", [], 1, "", judged=judged)
    await wmain._persist(store, [run], cfg, now, resolved)
    return store, sender, n, resolved


async def test_judged_clean_run_then_batch_announces_it_once_as_already_cleared() -> None:
    store, sender, n, resolved = await _open_then_close(judged=True)
    await n.flush(at(15, 50), resolved, 30)
    assert len(sender.texts) == 1 and "fake token problem" in sender.texts[0]
    assert "(already cleared)" in sender.texts[0]
    await n.flush(at(16, 10), [], 30)
    await WatcherNotifier(store, sender, NCFG).flush(at(16, 30), [], 30)  # restart
    assert len(sender.texts) == 1


async def test_quiet_close_of_an_unjudged_run_is_never_announced_as_cleared() -> None:
    store, sender, n, resolved = await _open_then_close(judged=False)
    assert resolved == []  # not handed to the notifier either
    await n.flush(at(15, 50), resolved, 30)
    await n.flush(at(16, 10), [], 30)
    await WatcherNotifier(store, sender, NCFG).flush(at(16, 30), [], 30)  # restart
    assert sender.texts == []
