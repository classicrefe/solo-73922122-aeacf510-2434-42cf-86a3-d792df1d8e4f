"""SQLite schema and connection helpers.

The catalog is intentionally small (at most 16 lessons per the product brief),
so plain sqlite3 with explicit transactions is enough and keeps the image thin.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB_PATH = "data/pottery.db"

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS lessons (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    lesson_no     INTEGER NOT NULL UNIQUE CHECK (lesson_no BETWEEN 1 AND 16),
    title         TEXT    NOT NULL,
    current_version INTEGER,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS versions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    lesson_id     INTEGER NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
    version_no    INTEGER NOT NULL CHECK (version_no >= 1),
    body          TEXT    NOT NULL DEFAULT '',
    note          TEXT    NOT NULL DEFAULT '',
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (lesson_id, version_no)
);

-- Knowledge points are versioned: "prereq" must be understood before reading
-- the version; "learned" is what the version teaches. Codes are stable across
-- versions so a re-issued lesson can deepen an existing point.
CREATE TABLE IF NOT EXISTS knowledge_points (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id    INTEGER NOT NULL REFERENCES versions(id) ON DELETE CASCADE,
    kind          TEXT    NOT NULL CHECK (kind IN ('prereq','learned')),
    code          TEXT    NOT NULL,
    label         TEXT    NOT NULL,
    position      INTEGER NOT NULL DEFAULT 0,
    UNIQUE (version_id, kind, code)
);

CREATE TABLE IF NOT EXISTS progress (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    student       TEXT    NOT NULL,
    lesson_id     INTEGER NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
    version_no    INTEGER NOT NULL,
    is_late       INTEGER NOT NULL DEFAULT 0 CHECK (is_late IN (0,1)),
    reported_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (student, lesson_id, version_no)
);

CREATE INDEX IF NOT EXISTS idx_progress_student ON progress(student, lesson_id);
-- The report fast path looks for progress rows newer than the student's
-- compaction watermark; this index makes that a range seek instead of a scan.
CREATE INDEX IF NOT EXISTS idx_progress_student_id ON progress(student, id);
CREATE INDEX IF NOT EXISTS idx_points_version ON knowledge_points(version_id, kind, position);
CREATE INDEX IF NOT EXISTS idx_versions_lesson ON versions(lesson_id, version_no);

-- Consolidated per-student knowledge.  "Old records" (progress rows at or
-- below student_compaction.watermark_progress_id) are folded into one row per
-- code here, keeping the earliest report as the citation.  Rows above the
-- watermark stay authoritative in ``progress`` and are merged at read time, so
-- reports are correct even while consolidation is running or after a crash.
CREATE TABLE IF NOT EXISTS student_knowledge (
    student            TEXT    NOT NULL,
    code               TEXT    NOT NULL,
    label              TEXT    NOT NULL,
    lesson_no          INTEGER NOT NULL,
    version_no         INTEGER NOT NULL,
    reported_at        TEXT    NOT NULL,
    source_progress_id INTEGER NOT NULL,
    position           INTEGER NOT NULL,
    PRIMARY KEY (student, code)
);

CREATE INDEX IF NOT EXISTS idx_student_knowledge_order
    ON student_knowledge(student, reported_at, source_progress_id, position, code);

CREATE TABLE IF NOT EXISTS student_compaction (
    student               TEXT    PRIMARY KEY,
    watermark_progress_id INTEGER NOT NULL DEFAULT 0,
    updated_at            TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- Students with progress rows still waiting to be folded.  Reports enqueue
-- themselves in the same write transaction as the progress insert, so the
-- background compactor finds work in O(1) instead of rescanning all history.
CREATE TABLE IF NOT EXISTS compaction_queue (
    student     TEXT PRIMARY KEY,
    enqueued_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
"""


def resolve_db_path(path: str | None = None) -> str:
    raw = path or os.environ.get("POTTERY_DB_PATH") or DEFAULT_DB_PATH
    if raw != ":memory:":
        Path(raw).parent.mkdir(parents=True, exist_ok=True)
    return raw


def connect(path: str | None = None) -> sqlite3.Connection:
    # FastAPI may run the dependency and the sync endpoint on different
    # threadpool threads, so the per-request connection must not be
    # thread-affine.
    conn = sqlite3.connect(resolve_db_path(path), isolation_level=None, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Write transaction. IMMEDIATE takes the write lock up front so that
    read-modify-write sequences (publish version, report progress) cannot
    interleave."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def read_snapshot(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One consistent read snapshot.

    In WAL mode the snapshot is pinned by the first SELECT after BEGIN, so a
    recommendation computed inside this block sees exactly one committed
    catalog revision and one committed progress revision, even if editors
    publish or students report concurrently.
    """
    conn.execute("BEGIN")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
