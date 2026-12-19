"""Incremental, read-only reader of the engine's daily log (logs/trading-YYYY-MM-DD.log).

The log is up to ~200 MB a day and is being written while we read: the file is opened read-only
in binary, never locked, and only the bytes after the stored offset are read (capped per scan).
Only WARNING/ERROR/CRITICAL events are kept (30 min by default) so memory stays small.

Line format: ``DD-MM-YYYY HH:MM:SS.mmm | LEVEL    | component(<=20) | message`` (IST). Python
tracebacks that reach the log through the stdout capture arrive as one ERROR line per traceback
line with component ``api_stdout``; such a run is merged into ONE event whose signature is the
final (exception) line.
"""

from __future__ import annotations

import asyncio
import re
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

IST = timezone(timedelta(hours=5, minutes=30))
SCAN_INTERVAL = timedelta(seconds=20)
KEPT_LEVELS = frozenset({"WARNING", "ERROR", "CRITICAL"})
_ERROR_LEVELS = frozenset({"ERROR", "CRITICAL"})
_STDOUT = "api_stdout"
_MAX_EVENTS = 50_000
_MAX_EVENT_LINES = 200
_MAX_EVENT_CHARS = 20_000
_SIG_LEN = 160
_KEY_FILE = "logscan:file"
_KEY_OFFSET = "logscan:offset"

_LINE = re.compile(
    r"^(\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}\.\d{3}) \| (\w+)\s*\| ([^|]*?)\s*\| ?(.*)$"
)
_DRIVE_PATH = re.compile(r"[A-Za-z]:[\\/][^\s'\"]*")
_QUOTED_ID = re.compile(r"""(['"])([A-Za-z0-9_\-:.]{4,40})\1""")
_PREFIXED_ID = re.compile(r"\b[A-Z]{2,5}-[0-9A-Fa-f]{6,}\b")
_HEX = re.compile(r"\b(?:0x[0-9a-fA-F]+|[0-9a-f]{8,})\b")
_DIGITS = re.compile(r"\d+")
_CHAIN_MARKERS = (
    "During handling of the above exception",
    "The above exception was the direct cause",
)


class StateStore(Protocol):
    async def get_state(self, key: str) -> str | None: ...
    async def set_state(self, key: str, value: str) -> None: ...


@dataclass(frozen=True)
class LogEvent:
    ts: datetime
    level: str
    component: str
    text: str
    signature: str


def signature_of(component: str, text: str) -> str:
    """Stable grouping key: ids, hex, paths and numbers replaced so repeats of one fault match."""
    s = _DRIVE_PATH.sub("PATH", text)
    s = _QUOTED_ID.sub(lambda m: "'ID'" if any(c.isdigit() for c in m.group(2)) else m.group(0), s)
    s = _PREFIXED_ID.sub("ID", s)
    s = _HEX.sub("HEX", s)
    s = _DIGITS.sub("N", s)
    return f"{component}|{s.strip()}"[:_SIG_LEN]


@dataclass
class _Pending:
    ts: datetime
    level: str
    component: str
    lines: list[str]


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=IST)


def _last_nonblank(lines: list[str]) -> str:
    for ln in reversed(lines):
        if ln.strip():
            return ln
    return ""


def _make_event(p: _Pending) -> LogEvent:
    text = "\n".join(p.lines)[:_MAX_EVENT_CHARS]
    return LogEvent(
        p.ts, p.level, p.component, text, signature_of(p.component, _last_nonblank(p.lines).strip())
    )


def _read_chunk(path: Path, offset: int, cap: int) -> bytes:
    with path.open("rb") as fh:
        fh.seek(offset)
        return fh.read(cap)


class LogScanner:
    def __init__(
        self,
        log_dir: Path,
        state: StateStore,
        *,
        max_bytes_per_scan: int = 8_000_000,
        first_scan_tail_bytes: int = 2_000_000,
        window_minutes: int = 30,
    ) -> None:
        self._dir = Path(log_dir)
        self._state = state
        self._max_bytes = max_bytes_per_scan
        self._tail_bytes = first_scan_tail_bytes
        self._retain = timedelta(minutes=window_minutes)
        self._events: deque[LogEvent] = deque(maxlen=_MAX_EVENTS)
        self._pending: _Pending | None = None
        self._loaded = False
        self._resumed = True
        self._file: str | None = None
        self._offset = 0
        self._stored: tuple[str | None, int] | None = None
        self._last_scan: datetime | None = None
        self._now: datetime | None = None

    @property
    def log_dir(self) -> Path:
        return self._dir

    async def scan(self, now: datetime) -> None:
        """Read the new bytes of today's log (at most once per 20 s) and update the window."""
        now = _aware(now)
        if self._last_scan is not None and now - self._last_scan < SCAN_INTERVAL:
            return
        if not self._loaded:
            await self._load_state()
        self._last_scan = now
        self._now = now
        name = f"trading-{now:%Y-%m-%d}.log"
        path = self._dir / name
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            self._prune(now)  # a fresh day before the first line is normal
            return
        except OSError:
            self._last_scan = None  # every caller must see the failure, not only the first
            raise
        if self._file != name:
            self._file = name
            # a rollover file is tiny (read whole); after a restart it may be huge (recent tail only)
            self._offset = max(0, size - self._tail_bytes)
            self._pending = None
        elif self._offset > size:
            self._offset = 0  # truncated or rotated
            self._pending = None
        if self._resumed:
            # first scan after a restart: a stored offset far behind must not mean a huge replay
            self._offset = max(self._offset, size - self._tail_bytes)
            self._resumed = False
        if self._offset < size:
            try:
                chunk = await asyncio.to_thread(_read_chunk, path, self._offset, self._max_bytes)
            except FileNotFoundError:
                self._prune(now)  # removed between the stat and the read
                return
            except OSError:
                self._last_scan = None
                raise
            cut = chunk.rfind(b"\n") + 1
            if cut == 0 and len(chunk) >= self._max_bytes:
                cut = len(chunk)  # one absurdly long line: do not stall on it forever
            if cut:
                self._feed(chunk[:cut].decode("utf-8", errors="replace"))
                self._offset += cut
        self._prune(now)
        await self._persist()

    def window(
        self,
        minutes: int,
        levels: frozenset[str] = frozenset({"ERROR", "CRITICAL"}),
        include_pending: bool = True,
    ) -> list[LogEvent]:
        """Kept events (WARNING and above) of the last `minutes`, oldest first, filtered by level.

        A traceback still being written carries a provisional signature (its last line so far);
        ``include_pending=False`` leaves it out, for callers that must not act on it twice."""
        if self._now is None:
            return []
        cutoff = self._now - timedelta(minutes=minutes)
        out = [e for e in self._events if e.ts >= cutoff and e.level in levels]
        p = self._pending
        if include_pending and p is not None and p.ts >= cutoff and p.level in levels:
            out.append(_make_event(p))  # a traceback still being written is visible, once
        return out

    async def _load_state(self) -> None:
        name = await self._state.get_state(_KEY_FILE)
        raw = await self._state.get_state(_KEY_OFFSET)
        try:
            offset = int(raw) if raw is not None else None
        except ValueError:
            offset = None
        if name and offset is not None and offset >= 0:
            self._file, self._offset = name, offset
        self._stored = (self._file, self._offset)
        self._loaded = True

    async def _persist(self) -> None:
        if self._file is None or (self._file, self._offset) == self._stored:
            return
        await self._state.set_state(_KEY_FILE, self._file)
        await self._state.set_state(_KEY_OFFSET, str(self._offset))
        self._stored = (self._file, self._offset)

    def _prune(self, now: datetime) -> None:
        cutoff = now - self._retain
        while self._events and self._events[0].ts < cutoff:
            self._events.popleft()

    def _flush(self) -> None:
        if self._pending is not None:
            self._events.append(_make_event(self._pending))
            self._pending = None

    def _feed(self, text: str) -> None:
        for raw in text.split("\n"):
            raw = raw.rstrip("\r")
            m = _LINE.match(raw)
            if m is None:
                # continuation lines belong only to a pending api_stdout event; anything else is noise
                if (
                    self._pending is not None
                    and len(self._pending.lines) < _MAX_EVENT_LINES
                    and raw
                ):
                    self._pending.lines.append(raw)
                continue
            level = m.group(2).upper()
            comp = m.group(3)
            body = m.group(4)
            p = self._pending
            if (
                p is not None
                and comp == _STDOUT
                and p.component == _STDOUT
                and level in _ERROR_LEVELS
                and p.level in _ERROR_LEVELS
                and not self._starts_new_traceback(p, body)
            ):
                if len(p.lines) < _MAX_EVENT_LINES:
                    p.lines.append(body)
                continue
            self._flush()
            if level not in KEPT_LEVELS:
                continue
            try:
                ts = datetime.strptime(m.group(1), "%d-%m-%Y %H:%M:%S.%f").replace(tzinfo=IST)
            except ValueError:
                continue
            new = _Pending(ts, level, comp, [body])
            if comp == _STDOUT:
                self._pending = new
            else:
                self._events.append(_make_event(new))

    @staticmethod
    def _starts_new_traceback(p: _Pending, body: str) -> bool:
        if not body.startswith("Traceback (most recent call last)"):
            return False
        # a chained exception ("During handling ... another exception occurred") is still one fault
        return not _last_nonblank(p.lines).startswith(_CHAIN_MARKERS)
