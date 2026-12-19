"""Telegram notifier for the watcher: turns stored incidents into messages.

``TelegramSender`` is the transport (``send(text) -> bool``); ``WatcherNotifier.flush`` runs once
per tick and sends, in this order: P1 now (one message for all), CLEARED, P2 batch, P3 digest,
morning reminder, morning alive. Telegram uses HTML parse mode, so every dynamic string goes
through ``html.escape``.

Failure rules: a send that fails leaves ``notified_at`` NULL so the next flush retries it; a
send that works but whose ``mark_notified`` fails is remembered in memory so only the marking is
retried; once-a-day state is written only after a successful send, kept in memory at once and
retried until the write lands (so a failing write never repeats a message). ``flush`` never raises,
except ``asyncio.CancelledError`` and a ``TimeoutError`` from the writer pool (the caller drops
a wedged pool, as it does for every other store write).
"""

from __future__ import annotations

import asyncio
import html
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from src.infrastructure.logger import get_logger
from src.market.calendar import is_trading_day
from src.notifications.config import load_notification_config
from src.notifications.telegram import TelegramTransport
from src.watcher.settings import FIX_ACTIONS
from src.watcher.store import IncidentRow, IncidentStore

log = get_logger("watcher.notify")

# Event checks: their rows just age out of a lookback window, so a resolve is not good news.
EVENT_CHECK_IDS = frozenset(
    {
        "money.closed_missing_pnl",
        "money.pnl_mismatch",
        "money.fill_outside_bar",
        "money.loss_beyond_risk",
    }
)
# The 08:45 alive and 09:05 reminder are morning messages: sent only inside this window after
# their time, so a restart at 09:10 still sends them but a start at 14:00 does not.
CATCHUP_WINDOW_MIN = 60
# TelegramTransport can block 3 tries x 8 s + 1 s + 2 s backoff = 27 s; hard stop just above it.
SEND_TIMEOUT_S = 30.0
# A send that failed after this long hit the network timeouts: the rest of the flush is skipped.
SLOW_FAIL_S = 10.0
MAX_MESSAGE_CHARS = 3800  # Telegram allows 4096; counted on the escaped text, with headroom
MAX_LINE_CHARS = 300
# Total time one flush may spend sending. A tick is 30 s and the watcher heartbeat is written
# before the flush; with heartbeat_dead_s = 90 a few slow sends must not stretch the gap.
FLUSH_BUDGET_S = 40.0
_MODE_RANK = {"live": 0, "system": 1, "paper": 2}  # inside one message, money first
_MORE_RESERVE = 40  # room kept for the "+N more" footer

_CLEARED_KEY = "cleared_queue"


def _minutes(hhmm: str) -> int:
    t = datetime.strptime(hhmm, "%H:%M")
    return t.hour * 60 + t.minute


@dataclass(frozen=True)
class NotifyConfig:
    p2_batch_minutes: int
    p3_digest_hhmm: str
    reminder_hhmm: str
    alive_hhmm: str
    store_timeout_s: float = 20.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any], store_timeout_s: float = 20.0) -> NotifyConfig:
        """Build from the ``notify`` block of watcher.json. Raises ValueError on any problem."""
        try:
            cfg = cls(
                p2_batch_minutes=int(raw["p2_batch_minutes"]),
                p3_digest_hhmm=str(raw["p3_digest_hhmm"]),
                reminder_hhmm=str(raw["reminder_hhmm"]),
                alive_hhmm=str(raw["alive_hhmm"]),
                store_timeout_s=float(store_timeout_s),
            )
            for hhmm in (cfg.p3_digest_hhmm, cfg.reminder_hhmm, cfg.alive_hhmm):
                _minutes(hhmm)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"watcher notify config invalid: {exc!r}") from exc
        if cfg.p2_batch_minutes <= 0:
            raise ValueError("watcher notify config: p2_batch_minutes must be positive")
        return cfg


class TelegramSender:
    """``await sender(text) -> ok`` over the engine's Telegram credentials. Never raises.

    ``aclose`` closes the transport's aiohttp session; callers that only need ``send`` ignore it.
    """

    def __init__(self, transport: TelegramTransport | None) -> None:
        self._transport = transport

    async def __call__(self, text: str) -> bool:
        if self._transport is None:
            log.warning("watcher_telegram_not_sent", extra={"ctx": {"reason": "no credentials"}})
            return False
        ok, err = await self._transport.send(text)
        if not ok:
            log.warning("watcher_telegram_send_failed", extra={"ctx": {"err": err}})
        return ok

    async def aclose(self) -> None:
        if self._transport is not None:
            await self._transport.aclose()


def make_send() -> Callable[[str], Awaitable[bool]]:
    """Return an async ``send(text) -> ok`` using the engine's Telegram credentials."""
    cfg = load_notification_config()
    if not cfg.credentials_present:
        log.warning("watcher_telegram_credentials_missing")
        return TelegramSender(None)
    return TelegramSender(TelegramTransport(cfg.bot_token, cfg.chat_id, cfg.transport))


def _labelled(mode: str | None, message: str) -> str:
    """Every incident line starts with PAPER, LIVE or SYSTEM."""
    label = (mode or "system").upper()
    message = " ".join(message.split())  # one line per incident, whatever the check wrote
    return message if message.startswith(label + " ") else f"{label} {message}"


def _compose(header: str, lines: list[str]) -> str:
    """Header plus as many lines as fit; the rest become one "+N more" line.

    Lines are cut on the raw text and escaped afterwards, so an entity is never split.
    """
    out = [html.escape(header)]
    used = len(out[0])
    shown = 0
    for line in lines:
        raw = line if len(line) <= MAX_LINE_CHARS else line[: MAX_LINE_CHARS - 1] + "…"
        esc = html.escape(raw)
        if used + 1 + len(esc) + _MORE_RESERVE > MAX_MESSAGE_CHARS:
            break
        out.append(esc)
        used += 1 + len(esc)
        shown += 1
    if shown < len(lines):
        out.append(f"+{len(lines) - shown} more on the Watcher page")
    return "\n".join(out)


def fix_text(
    kind: str, action: str, incident_id: int, incident_message: str | None, result: str
) -> str:
    """One fix-request message. ``kind``: FIXED, FIX FAILED, FIX REFUSED or NOT VERIFIED."""
    known = FIX_ACTIONS.get(action)
    message = " ".join((incident_message or "incident no longer stored").split())
    return _compose(
        f"SYSTEM FIX: {kind}",
        [
            f"Action: {known.label if known else action}",
            f"Incident #{incident_id}: {message}",
            f"Result: {' '.join(result.split())}",
        ],
    )


def _rank(mode: str | None) -> int:
    return _MODE_RANK.get((mode or "system").lower(), 1)


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        log.warning("watcher_state_bad_datetime", extra={"ctx": {"raw": raw[:40]}})
        return None
    return dt if dt.tzinfo is not None else None


class WatcherNotifier:
    def __init__(
        self,
        store: IncidentStore,
        send: Callable[[str], Awaitable[bool]],
        cfg: NotifyConfig,
    ) -> None:
        self.store = store  # run_loop swaps this when it rebuilds a wedged writer pool
        self._send = send
        self._cfg = cfg
        self._sent: set[tuple[int, str]] = set()  # (id, severity) sent, mark_notified failed
        self._cleared_sent: set[int] = set()  # CLEARED sent, queue not yet emptied in the DB
        self._incoming: list[dict[str, Any]] = []  # resolved rows not yet in the DB queue
        self._queue: list[dict[str, Any]] | None = None  # this flush's CLEARED queue
        self._state: dict[str, str] = {}  # state values written (or being written) by this process
        self._dirty: set[str] = set()  # keys in _state whose DB write has not landed yet
        self._skip_sends = False
        self._flush_start = 0.0

    async def flush(self, now: datetime, resolved: list[IncidentRow], checks_total: int) -> None:
        """Send whatever is due. See the module docstring for the failure rules."""
        self._take_resolved(resolved)  # first, with no await: nothing handed in is ever lost
        self._skip_sends = False
        self._queue = None
        self._flush_start = time.monotonic()
        sections: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
            ("state", self._retry_state_writes),
            ("cleared_queue", self._enqueue_cleared),  # queued before anything is sent
            ("p1", lambda: self._p1(now)),
            ("cleared", self._send_cleared),
            ("p2", lambda: self._p2(now)),
            ("p3", lambda: self._p3(now)),
            ("reminder", lambda: self._reminder(now)),
            ("alive", lambda: self._alive(now, checks_total)),
        )
        for name, section in sections:
            try:
                await section()
            except TimeoutError:
                raise  # only a store call can time out here: the caller rebuilds the pool
            except Exception as exc:  # noqa: BLE001 - one failing section must not block the rest
                log.warning(
                    "watcher_notify_section_failed",
                    extra={"ctx": {"section": name, "err": repr(exc)}},
                )

    async def send_fix(self, text: str, timeout_s: float) -> bool:
        """Send one fix-request message now, outside the flush and its batching. True if sent."""
        try:
            ok = bool(
                await asyncio.wait_for(self._send(text), timeout=min(SEND_TIMEOUT_S, timeout_s))
            )
        except Exception as exc:  # noqa: BLE001 - a transport failure is a failed send
            log.warning("watcher_notify_failed", extra={"ctx": {"what": "fix", "err": repr(exc)}})
            return False
        if not ok:
            log.warning("watcher_notify_failed", extra={"ctx": {"what": "fix"}})
        return ok

    # ---- plumbing -------------------------------------------------------------------------

    async def _st(self, coro: Awaitable[Any]) -> Any:
        return await asyncio.wait_for(coro, timeout=self._cfg.store_timeout_s)

    async def _deliver(self, text: str, what: str) -> bool:
        if self._skip_sends:
            return False
        remaining = FLUSH_BUDGET_S - (time.monotonic() - self._flush_start)
        if remaining <= 0:
            log.warning("watcher_notify_budget_spent", extra={"ctx": {"what": what}})
            return False
        t0 = time.monotonic()
        try:
            ok = bool(
                await asyncio.wait_for(self._send(text), timeout=min(SEND_TIMEOUT_S, remaining))
            )
        except Exception as exc:  # noqa: BLE001 - a transport failure is a failed send
            log.warning("watcher_notify_failed", extra={"ctx": {"what": what, "err": repr(exc)}})
            ok = False
        else:
            if not ok:
                log.warning("watcher_notify_failed", extra={"ctx": {"what": what}})
        if not ok and time.monotonic() - t0 >= SLOW_FAIL_S:
            self._skip_sends = True  # the network is down: do not stack more timeouts this tick
        return ok

    async def _mark(self, rows: list[IncidentRow], now: datetime) -> None:
        """Record rows as notified. On failure remember them so they are never re-sent."""
        if not rows:
            return
        keys = {(r.id, r.severity) for r in rows}
        try:
            await self._st(self.store.mark_notified([r.id for r in rows], now))
        except TimeoutError:
            self._sent |= keys
            raise
        except Exception as exc:  # noqa: BLE001
            self._sent |= keys
            log.warning("watcher_mark_notified_failed", extra={"ctx": {"err": repr(exc)}})
        else:
            self._sent -= keys

    async def _send_rows(
        self,
        rows: list[IncidentRow],
        header: str,
        now: datetime,
        state: tuple[str, str] | None = None,
    ) -> bool:
        """Send one message for the new ``rows``, record ``state``, then mark. True when sent.

        New rows go first; marks left over from an earlier send are retried after. The state is
        recorded before marking, so a mark that times out cannot cause a second batch or digest.
        """
        already = [r for r in rows if (r.id, r.severity) in self._sent]
        todo = sorted(
            (r for r in rows if (r.id, r.severity) not in self._sent),
            key=lambda r: (_rank(r.mode), r.id),
        )
        sent = False
        if todo:
            lines = [
                _labelled(r.mode, r.message)
                + (" (already cleared)" if r.lifecycle == "RESOLVED" else "")
                for r in todo
            ]
            sent = await self._deliver(_compose(f"{header} ({len(todo)})", lines), header)
        if sent:
            self._sent |= {(r.id, r.severity) for r in todo}  # sent, even if marking fails below
            if state is not None:
                await self._record(*state)
            await self._mark(todo, now)
        await self._mark(already, now)
        return sent

    async def _get_state(self, key: str) -> str | None:
        if key in self._state:
            return self._state[key]
        return await self._st(self.store.get_state(key))  # type: ignore[no-any-return]

    async def _done_today(self, key: str, now: datetime) -> bool:
        return await self._get_state(key) == now.date().isoformat()

    async def _record(self, key: str, value: str) -> None:
        """Remember a state value at once, then write it. A failed write is retried every flush
        and the in-memory value is used meanwhile, so it never causes a repeat."""
        self._state[key] = value
        self._dirty.add(key)
        await self._write_state(key)

    async def _write_state(self, key: str) -> None:
        try:
            await self._st(self.store.set_state(key, self._state[key]))
        except TimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("watcher_state_write_failed", extra={"ctx": {"key": key, "err": repr(exc)}})
        else:
            self._dirty.discard(key)

    async def _retry_state_writes(self) -> None:
        for key in sorted(self._dirty):
            await self._write_state(key)

    @staticmethod
    def _in_window(now: datetime, hhmm: str) -> bool:
        start = _minutes(hhmm)
        mins = now.hour * 60 + now.minute
        return start <= mins < start + CATCHUP_WINDOW_MIN

    # ---- sections -------------------------------------------------------------------------

    async def _p1(self, now: datetime) -> None:
        rows = await self._st(self.store.unsent("P1"))
        if rows:
            await self._send_rows(rows, "ASHWAX WATCHER P1, act now", now)

    async def _p2(self, now: datetime) -> None:
        rows = await self._st(self.store.unsent("P2"))
        if not rows:
            return
        last = _parse_dt(await self._get_state("last_p2_batch"))
        if last is not None and now - last < timedelta(minutes=self._cfg.p2_batch_minutes):
            return
        await self._send_rows(
            rows, "ASHWAX WATCHER P2, wrong behaviour", now, ("last_p2_batch", now.isoformat())
        )

    async def _p3(self, now: datetime) -> None:
        if not is_trading_day(now.date()):
            return
        if now.hour * 60 + now.minute < _minutes(self._cfg.p3_digest_hhmm):
            return
        if await self._done_today("last_p3_digest", now):
            return
        rows = await self._st(self.store.unsent("P3"))
        # Empty: send nothing and store nothing, so a P3 opened later today still goes out.
        if rows:
            await self._send_rows(
                rows,
                "ASHWAX WATCHER P3 daily digest",
                now,
                ("last_p3_digest", now.date().isoformat()),
            )

    async def _reminder(self, now: datetime) -> None:
        if not (is_trading_day(now.date()) and self._in_window(now, self._cfg.reminder_hhmm)):
            return
        if await self._done_today("last_reminder", now):
            return
        # Every open, unacknowledged P1 and P2, whenever it was notified.
        rows = [
            r
            for r in await self._st(self.store.open_rows())
            if r.severity in ("P1", "P2") and r.acknowledged_at is None
        ]
        if not rows:
            return  # nothing to say, nothing stored
        rows.sort(key=lambda r: (_rank(r.mode), r.severity, r.id))
        lines = [f"{r.severity} {_labelled(r.mode, r.message)}" for r in rows]
        text = _compose(f"ASHWAX WATCHER still open ({len(rows)})", lines)
        if await self._deliver(text, "reminder"):
            await self._record("last_reminder", now.date().isoformat())

    async def _alive(self, now: datetime, checks_total: int) -> None:
        if not (is_trading_day(now.date()) and self._in_window(now, self._cfg.alive_hhmm)):
            return
        if await self._done_today("last_alive", now):
            return
        n_open = len(await self._st(self.store.open_rows()))
        text = f"ASHWAX WATCHER\nSYSTEM Watcher alive: {checks_total} checks, {n_open} open"
        if await self._deliver(text, "alive"):
            await self._record("last_alive", now.date().isoformat())

    # ---- CLEARED --------------------------------------------------------------------------

    def _take_resolved(self, resolved: list[IncidentRow]) -> None:
        for r in resolved:
            if r.severity != "P1" or r.check_id in EVENT_CHECK_IDS:
                continue
            if r.notified_at is None and (r.id, "P1") not in self._sent:
                continue  # the trader was never told, so there is nothing to clear
            self._incoming.append(
                {"id": r.id, "dedup_key": r.dedup_key, "mode": r.mode, "message": r.message}
            )

    @staticmethod
    def _parse_queue(raw: str | None) -> tuple[list[dict[str, Any]], bool]:
        """Return (queue, corrupt). Corrupt JSON is logged and treated as empty."""
        if not raw:
            return [], False
        try:
            data = json.loads(raw)
            if not isinstance(data, list) or not all(
                isinstance(e, dict) and isinstance(e.get("id"), int) and "message" in e
                for e in data
            ):
                raise ValueError("not a list of queue entries")
        except ValueError as exc:
            log.warning("watcher_cleared_queue_corrupt", extra={"ctx": {"err": repr(exc)}})
            return [], True
        return data, False

    async def _enqueue_cleared(self) -> None:
        """Merge newly resolved rows into the DB queue. Runs before any send of the flush."""
        raw = await self._st(self.store.get_state(_CLEARED_KEY))
        queue, corrupt = self._parse_queue(raw)
        known = {e["id"] for e in queue}
        merged = [
            e
            for e in queue + [e for e in self._incoming if e["id"] not in known]
            if e["id"] not in self._cleared_sent
        ]
        if corrupt or merged != queue:
            # Queued before sending, so a restart or a failed send never loses a CLEARED.
            await self._st(self.store.set_state(_CLEARED_KEY, json.dumps(merged)))
        self._incoming.clear()
        if not merged:
            self._cleared_sent.clear()
        self._queue = merged

    async def _send_cleared(self) -> None:
        """Send the queued CLEARED lines, except those whose fault is open again."""
        queue = self._queue
        if not queue:
            return
        try:
            open_keys = {r.dedup_key for r in await self._st(self.store.open_rows())}
        except TimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001 - cannot tell what reopened: send none this tick
            log.warning("watcher_cleared_skipped", extra={"ctx": {"err": repr(exc)}})
            return
        live = [e for e in queue if e.get("dedup_key") not in open_keys]
        if len(live) != len(queue):  # a stale CLEARED must never follow the new alert
            await self._st(self.store.set_state(_CLEARED_KEY, json.dumps(live)))
        if not live:
            return
        live.sort(key=lambda e: (_rank(e.get("mode")), e["id"]))
        lines = [f"CLEARED {_labelled(e.get('mode'), str(e['message']))}" for e in live]
        if not await self._deliver(
            _compose(f"ASHWAX WATCHER CLEARED ({len(live)})", lines), "cleared"
        ):
            return
        ids = {e["id"] for e in live}
        self._cleared_sent |= ids
        try:
            await self._st(self.store.set_state(_CLEARED_KEY, "[]"))
        except TimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001 - the ids stay in _cleared_sent: no repeat
            log.warning(
                "watcher_state_write_failed",
                extra={"ctx": {"key": _CLEARED_KEY, "err": repr(exc)}},
            )
        else:
            self._cleared_sent -= ids
