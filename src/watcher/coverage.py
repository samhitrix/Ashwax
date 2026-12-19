"""What the watcher does and does not watch.

``discover()`` lists every loop, route, table, strategy and page the system has, from the
source text alone (it imports nothing it lists). ``config/coverage.json`` maps each of them to
the check that looks at it, or to the honest reason nothing does. A test fails when something
discovered has no entry, so a new loop or route cannot go unlisted.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PATH = ROOT / "config" / "coverage.json"

# "behavior" is not discovered from code: it holds faults the system can have that are not a
# loop, route, table, strategy or page (today: an order retried repeatedly).
Kind = Literal["loop", "route", "table", "strategy", "page", "behavior"]
KINDS: tuple[Kind, ...] = ("loop", "route", "table", "strategy", "page", "behavior")

_LOOP_RE = re.compile(r'watched\(\s*f?"([^"]+)"')
_ROUTE_RE = re.compile(r'@app\.(get|post|put|delete|patch|websocket)\("([^"]+)"')
_ROUTER_RE = re.compile(r'@router\.(get|post|put|delete|patch)\("([^"]+)"')
_PREFIX_RE = re.compile(r'^router\s*=\s*APIRouter\(prefix="([^"]*)"', re.M)
_TABLE_RE = re.compile(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)", re.I)
_DROP_RE = re.compile(r"DROP TABLE (?:IF EXISTS )?(\w+)", re.I)
_PAGE_RE = re.compile(r"id: '([a-z0-9-]+)'")


@dataclass(frozen=True)
class CoverageItem:
    kind: Kind
    name: str
    check_id: str | None  # the check that looks at it, or None
    reason: str | None  # why nothing looks at it, or None
    note: str | None = None  # caveat text; not part of the exactly-one rule
    # Every check that reads the item, each with whether it is switched on (empty if none named).
    checks: tuple[tuple[str, bool], ...] = ()

    @property
    def status(self) -> str:
        """COVERED (all its checks run), PARTIAL (some do), or NOT_WATCHED (none)."""
        if self.check_id is None:
            return "NOT_WATCHED"
        return "COVERED" if all(on for _, on in self.checks) else "PARTIAL"

    def __post_init__(self) -> None:
        if (self.check_id is None) == (self.reason is None):
            raise ValueError(f"{self.kind} {self.name}: need exactly one of check_id / reason")


def parse_loops(text: str) -> set[str]:
    """Loop names from ``watched("name", ...)``; a templated name stays as literal text."""
    return set(_LOOP_RE.findall(text))


def parse_routes(text: str) -> set[str]:
    """``"GET /path"`` for every ``@app.<verb>`` route; router files add their prefix."""
    found = {f"{verb.upper()} {path}" for verb, path in _ROUTE_RE.findall(text)}
    m = _PREFIX_RE.search(text)
    prefix = m.group(1) if m else ""
    found |= {f"{verb.upper()} {prefix}{path}" for verb, path in _ROUTER_RE.findall(text)}
    return found


def discover(root: Path = ROOT) -> dict[str, set[str]]:
    """Every item the system has, by kind, read from source text. Imports none of it."""

    def read(rel: str) -> str:
        return (root / rel).read_text(encoding="utf-8")

    routes = parse_routes(read("src/api/server.py"))
    # Only routers that server.py mounts (include_router) count; the other files in
    # dashboard_api/routes are commented-out stubs that serve nothing.
    server = read("src/api/server.py")
    for m in re.finditer(r"from dashboard_api\.routes\.(\w+) import router", server):
        routes |= parse_routes(read(f"dashboard_api/routes/{m.group(1)}.py"))

    tables: set[str] = set()
    dropped: set[str] = set()
    for f in sorted((root / "migrations").glob("*.sql")):
        sql = re.sub(r"--[^\n]*", "", f.read_text(encoding="utf-8"))  # comments are not DDL
        tables |= {t.lower() for t in _TABLE_RE.findall(sql)}
        dropped |= {t.lower() for t in _DROP_RE.findall(sql)}

    registry = json.loads(read("config/strategies_registry.json"))
    return {
        "loop": parse_loops(read("src/orchestrator.py")),
        "route": routes,
        "table": tables - dropped,
        "strategy": {s["name"] for s in registry["strategies"]},
        "page": set(_PAGE_RE.findall(read("dashboard_react/src/components/Layout.tsx"))),
    }


def enabled_check_ids(checks_cfg: Mapping[str, Any]) -> set[str]:
    """Registered checks that ``config/watcher.json`` has not switched off (``enabled: false``)."""
    from src.watcher.checks import ALL_CHECKS

    return {c.id for c in ALL_CHECKS if (checks_cfg.get(c.id) or {}).get("enabled") is not False}


def coverage_report(
    cov_path: Path = DEFAULT_PATH,
    enabled_checks: Collection[str] | None = None,
    watcher_enabled: bool | None = None,
) -> list[CoverageItem]:
    """Every entry of ``coverage.json`` as a ``CoverageItem``.

    An entry may name one check or a list. It is COVERED while all of them run, PARTIAL while
    some do, NOT WATCHED when none does (switched off, or not registered). When the whole
    watcher is switched off in config nothing runs, so nothing is covered.
    ``enabled_checks=None`` reads the switches from ``config/watcher.json``.
    """
    if enabled_checks is None:
        from src.watcher.config import load_watcher_config

        cfg = load_watcher_config()
        enabled_checks = enabled_check_ids(cfg.checks)
        if watcher_enabled is None:
            watcher_enabled = cfg.enabled
    if watcher_enabled is None:
        watcher_enabled = True  # the caller named the running checks itself
    from src.watcher.checks import ALL_CHECKS

    registered = {c.id for c in ALL_CHECKS}
    raw = json.loads(Path(cov_path).read_text(encoding="utf-8"))
    out: list[CoverageItem] = []
    for kind, entries in raw.items():
        for name, e in entries.items():
            spec = e.get("check", [])
            ids: list[str] = [spec] if isinstance(spec, str) else list(spec)
            flags = tuple((c, watcher_enabled and c in enabled_checks) for c in ids)
            check = next((c for c, on in flags if on), None)
            reason = e.get("not_watched")
            if ids and check is None:
                if not watcher_enabled:
                    reason = "watcher is switched off in config/watcher.json"
                else:
                    why = (
                        "is switched off in config/watcher.json"
                        if any(c in registered for c in ids)
                        else "is not registered"
                    )
                    reason = f"check {', '.join(ids)} {why}"
            out.append(CoverageItem(kind, name, check, reason, e.get("note"), flags))
    return out


def summarize(items: list[CoverageItem]) -> dict[str, Any]:
    """Counts per kind, overall totals, and the NOT WATCHED and PARTIAL items listed per kind."""
    counts: dict[str, dict[str, int]] = {}
    not_watched: dict[str, list[dict[str, Any]]] = {}
    partial: dict[str, list[dict[str, Any]]] = {}
    for i in items:
        c = counts.setdefault(i.kind, {"total": 0, "watched": 0, "partial": 0, "notWatched": 0})
        c["total"] += 1
        if i.status == "COVERED":
            c["watched"] += 1
        elif i.status == "PARTIAL":
            c["partial"] += 1
            partial.setdefault(i.kind, []).append(
                {"name": i.name, "checks": [{"id": k, "enabled": on} for k, on in i.checks]}
            )
        else:
            c["notWatched"] += 1
            not_watched.setdefault(i.kind, []).append(
                {"name": i.name, "reason": i.reason, "note": i.note}
            )
    keys = ("total", "watched", "partial", "notWatched")
    totals = {k: sum(c[k] for c in counts.values()) for k in keys}
    return {"counts": counts, "totals": totals, "notWatched": not_watched, "partial": partial}
