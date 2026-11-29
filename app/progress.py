"""Student progress: reporting completion and deriving the known-point set.

A report is tied to the *actual* version the student read.  Late reports of a
superseded draft therefore only credit what that draft taught, never what the
current draft added later.

Old reports are folded into ``student_knowledge`` by :mod:`app.compaction`.
The report fast path (``known_codes_among``) only probes the codes the
reported version teaches, and merges progress rows above the compaction
watermark, so its cost does not grow with the student's history.
"""

from __future__ import annotations

import sqlite3

from . import catalog, compaction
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


def _known_rows_below_watermark(
    conn: sqlite3.Connection, student: str
) -> list[tuple]:
    """Consolidated knowledge rows, one per code, in citation order."""
    return [
        (
            row["reported_at"],
            row["source_progress_id"],
            row["position"],
            row["code"],
            row["label"],
            row["lesson_no"],
            row["version_no"],
        )
        for row in conn.execute(
            """
            SELECT code, label, lesson_no, version_no, reported_at,
                   source_progress_id, position
            FROM student_knowledge
            WHERE student = ?
            ORDER BY reported_at, source_progress_id, position, code
            """,
            (student,),
        ).fetchall()
    ]


def _known_rows_above_watermark(
    conn: sqlite3.Connection, student: str, watermark: int
) -> list[tuple]:
    """Learned points of progress rows the compactor has not folded yet."""
    return [
        (
            row["reported_at"],
            row["progress_id"],
            row["position"],
            row["code"],
            row["label"],
            row["lesson_no"],
            row["version_no"],
        )
        for row in conn.execute(
            """
            SELECT kp.code, kp.label, kp.position, p.id AS progress_id,
                   p.reported_at, l.lesson_no, v.version_no
            FROM progress p
            JOIN lessons l  ON l.id = p.lesson_id
            JOIN versions v ON v.lesson_id = p.lesson_id AND v.version_no = p.version_no
            JOIN knowledge_points kp ON kp.version_id = v.id AND kp.kind = 'learned'
            WHERE p.student = ? AND p.id > ?
            ORDER BY p.reported_at, p.id, kp.position, kp.code
            """,
            (student, watermark),
        ).fetchall()
    ]


def known_points(conn: sqlite3.Connection, student: str) -> list[KnownPoint]:
    """Union of learned points across every version the student reported.

    When the same code appears in several reports the earliest report wins, so
    the citation points at the first time the student demonstrated the point.
    Old reports live in ``student_knowledge`` (at most one row per code); any
    reports not consolidated yet are merged from ``progress`` in the same
    order, so the result is identical before and after compaction.
    """
    watermark = compaction.watermark(conn, student)
    rows = sorted(
        _known_rows_below_watermark(conn, student)
        + _known_rows_above_watermark(conn, student, watermark)
    )
    known: dict[str, KnownPoint] = {}
    for reported_at, _, _, code, label, lesson_no, version_no in rows:
        if code in known:
            continue
        known[code] = KnownPoint(
            code=code,
            label=label,
            learned_from=SourceRef(
                lesson_no=lesson_no,
                version_no=version_no,
                reported_at=reported_at,
            ),
        )
    return list(known.values())


def _chunks(items: list[str], size: int = 400):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def known_codes_among(
    conn: sqlite3.Connection, student: str, codes: set[str]
) -> set[str]:
    """Which of ``codes`` the student already knows.

    This is the report fast path: it looks at the consolidated summary with one
    primary-key probe per candidate code and only expands progress rows above
    the compaction watermark.  Its cost depends on the size of the reported
    version, not on how many records the student has accumulated.
    """
    if not codes:
        return set()
    watermark = compaction.watermark(conn, student)
    ordered = sorted(codes)
    known: set[str] = set()
    for chunk in _chunks(ordered):
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT code FROM student_knowledge "
            f"WHERE student = ? AND code IN ({marks})",
            (student, *chunk),
        ).fetchall():
            known.add(row["code"])
    if len(known) == len(codes):
        return known
    missing = [code for code in ordered if code not in known]
    for chunk in _chunks(missing):
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"""
            SELECT DISTINCT kp.code
            FROM progress p
            JOIN versions v ON v.lesson_id = p.lesson_id AND v.version_no = p.version_no
            JOIN knowledge_points kp ON kp.version_id = v.id AND kp.kind = 'learned'
            WHERE p.student = ? AND p.id > ? AND kp.code IN ({marks})
            """,
            (student, watermark, *chunk),
        ).fetchall():
            known.add(row["code"])
    return known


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
    # Learned points come first from points_for_version, but the caller needs
    # only the *learned* side: discard the prerequisite half explicitly.
    _, learned_points = catalog.points_for_version(conn, version["id"], payload.lesson_no)
    if created:
        # Snapshot prior knowledge before this report is persisted, so
        # "newly learned" is relative to what the student already had.  Only
        # the codes this version teaches are probed, so the lookup does not
        # grow with the number of records the student has accumulated.
        known_before = known_codes_among(
            conn, student, {p.code for p in learned_points}
        )
        newly = [p for p in learned_points if p.code not in known_before]
        # is_late is stamped once, at first report, against the then-current
        # version. Publishing a newer draft later does not retroactively turn a
        # timely report into a late one.
        is_late = payload.version_no != current
        conn.execute(
            "INSERT INTO progress (student, lesson_id, version_no, is_late) "
            "VALUES (?, ?, ?, ?)",
            (student, lesson["id"], payload.version_no, int(is_late)),
        )
        # Same write transaction as the insert, so the background compactor is
        # guaranteed to see the row.  Also covers seeded demo history.
        compaction.enqueue(conn, student)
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
