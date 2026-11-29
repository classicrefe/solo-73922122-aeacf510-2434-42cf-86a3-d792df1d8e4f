"""Student progress: reporting completion and deriving the known-point set.

A report is tied to the *actual* version the student read.  Late reports of a
superseded draft therefore only credit what that draft taught, never what the
current draft added later.
"""

from __future__ import annotations

import sqlite3

from . import catalog
from .db import transaction
from .errors import ConflictError
from .models import (
    KnownPoint,
    ProgressHistoryOut,
    ProgressIn,
    ProgressOut,
    ProgressRecord,
    SourceRef,
)
from .snapshots import snapshot


def known_points(conn: sqlite3.Connection, student: str) -> list[KnownPoint]:
    """Union of learned points across every version the student reported.

    When the same code appears in several reports the earliest report wins, so
    the citation points at the first time the student demonstrated the point.
    """
    rows = conn.execute(
        """
        SELECT kp.code, kp.label, l.lesson_no, v.version_no, p.reported_at
        FROM progress p
        JOIN lessons l  ON l.id = p.lesson_id
        JOIN versions v ON v.lesson_id = p.lesson_id AND v.version_no = p.version_no
        JOIN knowledge_points kp ON kp.version_id = v.id AND kp.kind = 'learned'
        WHERE p.student = ?
        ORDER BY p.reported_at, p.id, kp.position, kp.code
        """,
        (student,),
    ).fetchall()
    known: dict[str, KnownPoint] = {}
    for row in rows:
        if row["code"] in known:
            continue
        known[row["code"]] = KnownPoint(
            code=row["code"],
            label=row["label"],
            learned_from=SourceRef(
                lesson_no=row["lesson_no"],
                version_no=row["version_no"],
                reported_at=row["reported_at"],
            ),
        )
    return list(known.values())


def _learned_by_progress(
    conn: sqlite3.Connection, student: str
) -> dict[tuple[int, int], list[str]]:
    rows = conn.execute(
        """
        SELECT p.lesson_id, p.version_no, kp.code
        FROM progress p
        JOIN versions v ON v.lesson_id = p.lesson_id AND v.version_no = p.version_no
        JOIN knowledge_points kp ON kp.version_id = v.id AND kp.kind = 'learned'
        WHERE p.student = ?
        ORDER BY kp.position, kp.code
        """,
        (student,),
    ).fetchall()
    result: dict[tuple[int, int], list[str]] = {}
    for row in rows:
        result.setdefault((row["lesson_id"], row["version_no"]), []).append(row["code"])
    return result


def progress_records(conn: sqlite3.Connection, student: str) -> list[ProgressRecord]:
    rows = conn.execute(
        """
        SELECT p.lesson_id, l.lesson_no, p.version_no, p.reported_at, p.is_late
        FROM progress p
        JOIN lessons l ON l.id = p.lesson_id
        WHERE p.student = ?
        ORDER BY p.reported_at, p.id
        """,
        (student,),
    ).fetchall()
    learned = _learned_by_progress(conn, student)
    return [
        ProgressRecord(
            lesson_no=row["lesson_no"],
            version_no=row["version_no"],
            reported_at=row["reported_at"],
            is_late=bool(row["is_late"]),
            learned_codes=learned.get((row["lesson_id"], row["version_no"]), []),
        )
        for row in rows
    ]


def get_history(conn: sqlite3.Connection, student: str) -> ProgressHistoryOut:
    known = known_points(conn, student)
    return ProgressHistoryOut(
        student=student,
        progress=progress_records(conn, student),
        known=known,
        known_codes=[k.code for k in known],
    )


def report_progress(
    conn: sqlite3.Connection, student: str, payload: ProgressIn
) -> tuple[ProgressOut, bool]:
    """Record a completion report inside one write transaction.

    Returns (response, created).  Re-reporting the same lesson+version is
    idempotent and keeps the original timestamp.
    """
    with transaction(conn):
        result, created = report_progress_locked(conn, student, payload)
        # Read the revisions inside the same write transaction, so the reported
        # snapshot cannot already include a later publish/report.
        result.snapshot = snapshot(conn, student)
    return result, created


def report_progress_locked(
    conn: sqlite3.Connection, student: str, payload: ProgressIn
) -> tuple[ProgressOut, bool]:
    """Same as :func:`report_progress`, but the caller owns the transaction."""
    lesson = catalog.get_lesson_row(conn, payload.lesson_no)
    if lesson["current_version"] is None:
        raise ConflictError(f"课号 {payload.lesson_no} 尚无已发布课稿")
    version = catalog.get_version_row(conn, lesson["id"], payload.version_no)
    current = lesson["current_version"]

    existing = conn.execute(
        "SELECT * FROM progress WHERE student = ? AND lesson_id = ? AND version_no = ?",
        (student, lesson["id"], payload.version_no),
    ).fetchone()
    created = existing is None
    # Snapshot prior knowledge before this report is persisted, so
    # "newly learned" is relative to what the student already had.
    known_before = {k.code for k in known_points(conn, student)}
    # Learned points come first from points_for_version, but the caller needs
    # only the *learned* side: discard the prerequisite half explicitly.
    _, learned_points = catalog.points_for_version(conn, version["id"], payload.lesson_no)
    newly = [p for p in learned_points if p.code not in known_before]
    if created:
        # is_late is stamped once, at first report, against the then-current
        # version. Publishing a newer draft later does not retroactively turn a
        # timely report into a late one.
        is_late = payload.version_no != current
        conn.execute(
            "INSERT INTO progress (student, lesson_id, version_no, is_late) "
            "VALUES (?, ?, ?, ?)",
            (student, lesson["id"], payload.version_no, int(is_late)),
        )
        reported_at = conn.execute(
            "SELECT reported_at FROM progress WHERE student = ? AND lesson_id = ? AND version_no = ?",
            (student, lesson["id"], payload.version_no),
        ).fetchone()["reported_at"]
    else:
        is_late = bool(existing["is_late"])
        reported_at = existing["reported_at"]
        newly = []

    response = ProgressOut(
        student=student,
        lesson_no=payload.lesson_no,
        version_no=version["version_no"],
        is_late=is_late,
        current_version_no=current,
        already_reported=not created,
        learned_from_version=learned_points,
        newly_learned=newly,
        reported_at=reported_at,
    )
    return response, created
