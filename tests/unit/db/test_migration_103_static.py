"""Static checks on migration 103 (watcher fix requests): no database needed."""

from __future__ import annotations

import re
from pathlib import Path

_PATH = Path(__file__).parents[3] / "migrations" / "103_watcher_fix_requests.sql"


def _sql() -> str:
    assert _PATH.exists(), f"missing {_PATH}"
    return _PATH.read_text(encoding="utf-8")


def test_table_is_created_idempotently_with_every_column() -> None:
    m = re.search(r"CREATE TABLE IF NOT EXISTS watcher_fix_requests\s*\((.*?)\n\);", _sql(), re.S)
    assert m
    body = " ".join(m.group(1).split())
    for frag in (
        "id BIGSERIAL PRIMARY KEY",
        "incident_id BIGINT NOT NULL",
        "action TEXT NOT NULL",
        "requested_by TEXT NOT NULL CHECK (requested_by IN ('watcher', 'dashboard'))",
        "status TEXT NOT NULL DEFAULT 'PENDING' "
        "CHECK (status IN ('PENDING', 'RUNNING', 'DONE', 'FAILED', 'REFUSED'))",
        "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
        "finished_at TIMESTAMPTZ",
        "result TEXT",
        "outcome_notified_at TIMESTAMPTZ",
    ):
        assert frag in body, frag


def test_incident_id_matches_the_type_of_runtime_incidents_id() -> None:
    base = (_PATH.parent / "013_runtime_incidents.sql").read_text(encoding="utf-8")
    assert re.search(r"\bid\s+BIGSERIAL\s+PRIMARY KEY", base)  # BIGSERIAL is BIGINT
    assert re.search(r"incident_id\s+BIGINT\s+NOT NULL", _sql())


def test_status_index() -> None:
    assert re.search(
        r"CREATE INDEX IF NOT EXISTS \w+\s+ON watcher_fix_requests \(status, created_at\)\s*;",
        _sql(),
    )


def test_additive_only() -> None:
    sql = _sql()
    for word in ("DROP", "DELETE", "TRUNCATE", "UPDATE", "ALTER"):
        assert not re.search(rf"\b{word}\b", sql, re.I), word
    for stmt in re.findall(r"CREATE (?:UNIQUE )?(?:TABLE|INDEX)[^;(]*", sql):
        assert "IF NOT EXISTS" in stmt, stmt
