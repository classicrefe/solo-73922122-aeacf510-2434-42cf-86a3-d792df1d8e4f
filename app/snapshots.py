"""Consistent-state revisions reported alongside responses."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from .models import SnapshotOut


def snapshot(conn: sqlite3.Connection, student: str) -> SnapshotOut:
    """Identifiers of the committed state a response was computed from.

    ``catalog_revision`` is the largest version row id in the snapshot and
    ``progress_revision`` the largest progress row id for this student.  Both
    are read inside the same SQLite read snapshot as the payload, so clients
    can tell whether two recommendations used the same state.
    """
    catalog_revision = conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS r FROM versions"
    ).fetchone()["r"]
    progress_revision = conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS r FROM progress WHERE student = ?", (student,)
    ).fetchone()["r"]
    return SnapshotOut(
        catalog_revision=catalog_revision,
        progress_revision=progress_revision,
        captured_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    )
