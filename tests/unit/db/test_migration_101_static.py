"""Static checks on migration 101 (watcher schema): no database needed."""

from __future__ import annotations

import re
from pathlib import Path

_PATH = Path(__file__).parents[3] / "migrations" / "101_watcher.sql"

INCIDENT_COLUMNS = (
    "source",
    "mode",
    "last_seen",
    "occurrences",
    "evidence",
    "investigation",
    "absent_runs",
    "notified_at",
    "acknowledged_at",
    "mute_reason",
    "muted_until",
)
LOOP_STATUS_COLUMNS = (
    "loop_name",
    "state",
    "started_at",
    "last_tick",
    "ticks",
    "last_error",
    "last_error_at",
    "exited_at",
    "pid",
    "updated_at",
)
CHECK_RUN_COLUMNS = (
    "check_id",
    "grp",
    "status",
    "last_run",
    "duration_ms",
    "findings",
    "detail",
)
STATE_COLUMNS = ("key", "value", "updated_at")


def _sql() -> str:
    assert _PATH.exists(), f"missing {_PATH}"
    return _PATH.read_text(encoding="utf-8")


def _table_body(sql: str, table: str) -> str:
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {table}\s*\((.*?)\n\);", sql, re.S)
    assert m, table
    return m.group(1)


def test_file_exists() -> None:
    assert _PATH.exists()


def test_runtime_incidents_columns_added_idempotently() -> None:
    sql = _sql()
    for col in INCIDENT_COLUMNS:
        assert re.search(rf"ADD COLUMN IF NOT EXISTS {col}\s", sql), col
    assert re.search(r"ALTER TABLE\s+runtime_incidents", sql)
    assert not re.search(r"ADD COLUMN (?!IF NOT EXISTS)", sql)


def test_incident_column_types_and_defaults() -> None:
    sql = _sql()
    for frag in (
        "source TEXT NOT NULL DEFAULT 'engine'",
        "occurrences INT NOT NULL DEFAULT 1",
        "absent_runs INT NOT NULL DEFAULT 0",
        "evidence JSONB",
        "investigation JSONB",
        "last_seen TIMESTAMPTZ",
        "notified_at TIMESTAMPTZ",
        "acknowledged_at TIMESTAMPTZ",
        "muted_until TIMESTAMPTZ",
        "mute_reason TEXT",
    ):
        assert re.search(r"ADD COLUMN IF NOT EXISTS\s+" + r"\s+".join(frag.split()), sql), frag


def test_new_tables_created_idempotently_with_every_column() -> None:
    sql = _sql()
    for table, cols in (
        ("loop_status", LOOP_STATUS_COLUMNS),
        ("watcher_check_runs", CHECK_RUN_COLUMNS),
        ("watcher_state", STATE_COLUMNS),
    ):
        body = _table_body(sql, table)
        for col in cols:
            assert re.search(rf"^\s*{col}\s", body, re.M), (table, col)


def test_primary_keys_and_defaults() -> None:
    sql = _sql()
    assert re.search(r"loop_name\s+TEXT\s+PRIMARY KEY", sql)
    assert re.search(r"check_id\s+TEXT\s+PRIMARY KEY", sql)
    assert re.search(r"key\s+TEXT\s+PRIMARY KEY", sql)
    assert re.search(r"ticks\s+BIGINT\s+NOT NULL DEFAULT 0", sql)
    assert re.search(r"findings\s+INT\s+NOT NULL DEFAULT 0", sql)
    assert re.search(r"state\s+TEXT\s+NOT NULL", sql)
    assert re.search(r"grp\s+TEXT\s+NOT NULL", sql)
    assert re.search(r"last_run\s+TIMESTAMPTZ\s+NOT NULL", sql)
    assert re.search(r"value\s+TEXT\s+NOT NULL", sql)


def test_open_incident_index() -> None:
    sql = _sql()
    assert re.search(
        r"CREATE INDEX IF NOT EXISTS idx_incidents_source_open\s+"
        r"ON runtime_incidents \(source, invariant_id\)\s+WHERE lifecycle = 'OPEN'\s*;",
        sql,
    )


def test_no_destructive_statements() -> None:
    sql = _sql()
    assert not re.search(r"\bDROP\b", sql, re.I)
    assert not re.search(r"\bDELETE\b", sql, re.I)
    assert not re.search(r"\bTRUNCATE\b", sql, re.I)
    assert not re.search(r"\bUPDATE\b", sql, re.I)
    for stmt in re.findall(r"CREATE (?:UNIQUE )?(?:TABLE|INDEX)[^;(]*", sql):
        assert "IF NOT EXISTS" in stmt, stmt
