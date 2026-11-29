"""Catalog reads and writes.

All functions expect a connection whose transaction/snapshot lifecycle is
managed by the caller.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from .errors import ConflictError, InvalidInputError, NotFoundError
from .models import (
    ContentOut,
    KnowledgePoint,
    KnowledgePointIn,
    LessonDetail,
    LessonSummary,
    VersionIn,
    VersionOut,
    VersionSummary,
)

MAX_LESSONS = 16


def _row_to_point(row: sqlite3.Row, lesson_no: int | None = None) -> KnowledgePoint:
    return KnowledgePoint(
        code=row["code"],
        label=row["label"],
        version_no=row["version_no"],
        lesson_no=lesson_no,
    )


def points_for_version(conn: sqlite3.Connection, version_id: int, lesson_no: int) -> tuple[list[KnowledgePoint], list[KnowledgePoint]]:
    rows = conn.execute(
        """
        SELECT kp.kind, kp.code, kp.label, v.version_no
        FROM knowledge_points kp
        JOIN versions v ON v.id = kp.version_id
        WHERE kp.version_id = ?
        ORDER BY kp.kind, kp.position, kp.code
        """,
        (version_id,),
    ).fetchall()
    prereqs = [_row_to_point(r, lesson_no) for r in rows if r["kind"] == "prereq"]
    learned = [_row_to_point(r, lesson_no) for r in rows if r["kind"] == "learned"]
    return prereqs, learned


def get_lesson_row(conn: sqlite3.Connection, lesson_no: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM lessons WHERE lesson_no = ?", (lesson_no,)).fetchone()
    if row is None:
        raise NotFoundError(f"课号 {lesson_no} 不存在")
    return row


def get_version_row(conn: sqlite3.Connection, lesson_id: int, version_no: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM versions WHERE lesson_id = ? AND version_no = ?",
        (lesson_id, version_no),
    ).fetchone()
    if row is None:
        raise NotFoundError(f"该课没有第 {version_no} 版课稿")
    return row


def current_version_row(conn: sqlite3.Connection, lesson_row: sqlite3.Row) -> sqlite3.Row:
    if lesson_row["current_version"] is None:
        raise ConflictError(f"课号 {lesson_row['lesson_no']} 尚无已发布课稿")
    return get_version_row(conn, lesson_row["id"], lesson_row["current_version"])


def create_lesson(conn: sqlite3.Connection, lesson_no: int | None, title: str) -> sqlite3.Row:
    existing = conn.execute("SELECT COUNT(*) AS n FROM lessons").fetchone()["n"]
    if existing >= MAX_LESSONS:
        raise ConflictError(f"课程目录已达上限 {MAX_LESSONS} 节")
    if lesson_no is None:
        used = {r["lesson_no"] for r in conn.execute("SELECT lesson_no FROM lessons").fetchall()}
        free = [n for n in range(1, MAX_LESSONS + 1) if n not in used]
        if not free:
            raise ConflictError(f"课程目录已达上限 {MAX_LESSONS} 节")
        lesson_no = free[0]
    else:
        if conn.execute("SELECT 1 FROM lessons WHERE lesson_no = ?", (lesson_no,)).fetchone():
            raise ConflictError(f"课号 {lesson_no} 已存在")
    try:
        cur = conn.execute(
            "INSERT INTO lessons (lesson_no, title) VALUES (?, ?)",
            (lesson_no, title),
        )
    except sqlite3.IntegrityError as exc:  # CHECK (1..16) race / bad value
        raise InvalidInputError("课号必须在 1–16 之间") from exc
    return conn.execute("SELECT * FROM lessons WHERE id = ?", (cur.lastrowid,)).fetchone()


def publish_version(conn: sqlite3.Connection, lesson_no: int, payload: VersionIn) -> sqlite3.Row:
    lesson = get_lesson_row(conn, lesson_no)
    current = lesson["current_version"] or 0
    if payload.expected_current_version is not None and payload.expected_current_version != current:
        raise ConflictError(
            f"乐观锁失败：当前版次为 {current}，请求基于 {payload.expected_current_version}"
        )
    new_version_no = current + 1
    cur = conn.execute(
        "INSERT INTO versions (lesson_id, version_no, body, note) VALUES (?, ?, ?, ?)",
        (lesson["id"], new_version_no, payload.body, payload.note),
    )
    version_id = cur.lastrowid
    _insert_points(conn, version_id, "prereq", payload.prerequisites)
    _insert_points(conn, version_id, "learned", payload.learned)
    conn.execute(
        "UPDATE lessons SET current_version = ? WHERE id = ?",
        (new_version_no, lesson["id"]),
    )
    return get_version_row(conn, lesson["id"], new_version_no)


def _insert_points(
    conn: sqlite3.Connection, version_id: int, kind: str, points: Iterable[KnowledgePointIn]
) -> None:
    for position, point in enumerate(points):
        conn.execute(
            """
            INSERT INTO knowledge_points (version_id, kind, code, label, position)
            VALUES (?, ?, ?, ?, ?)
            """,
            (version_id, kind, point.code, point.label, position),
        )


def version_to_out(conn: sqlite3.Connection, version_row: sqlite3.Row, lesson_row: sqlite3.Row) -> VersionOut:
    prereqs, learned = points_for_version(conn, version_row["id"], lesson_row["lesson_no"])
    return VersionOut(
        lesson_no=lesson_row["lesson_no"],
        version_no=version_row["version_no"],
        title=lesson_row["title"],
        body=version_row["body"],
        note=version_row["note"],
        is_current=lesson_row["current_version"] == version_row["version_no"],
        created_at=version_row["created_at"],
        prerequisites=prereqs,
        learned=learned,
    )


def version_summary(conn: sqlite3.Connection, version_row: sqlite3.Row, lesson_no: int, current: int | None) -> VersionSummary:
    prereqs, learned = points_for_version(conn, version_row["id"], lesson_no)
    return VersionSummary(
        lesson_no=lesson_no,
        version_no=version_row["version_no"],
        is_current=current == version_row["version_no"],
        note=version_row["note"],
        created_at=version_row["created_at"],
        prerequisite_codes=[p.code for p in prereqs],
        learned_codes=[p.code for p in learned],
    )


def get_current_content(conn: sqlite3.Connection, lesson_no: int) -> ContentOut:
    lesson = get_lesson_row(conn, lesson_no)
    version = current_version_row(conn, lesson)
    prereqs, learned = points_for_version(conn, version["id"], lesson_no)
    return ContentOut(
        lesson_no=lesson_no,
        title=lesson["title"],
        version_no=version["version_no"],
        is_current=True,
        body=version["body"],
        note=version["note"],
        created_at=version["created_at"],
        prerequisites=prereqs,
        learned=learned,
    )


def list_lessons(conn: sqlite3.Connection) -> list[LessonSummary]:
    lessons = conn.execute("SELECT * FROM lessons ORDER BY lesson_no").fetchall()
    result: list[LessonSummary] = []
    for lesson in lessons:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM versions WHERE lesson_id = ?", (lesson["id"],)
        ).fetchone()["n"]
        prereq_codes: list[str] = []
        learned_codes: list[str] = []
        if lesson["current_version"] is not None:
            version = current_version_row(conn, lesson)
            prereqs, learned = points_for_version(conn, version["id"], lesson["lesson_no"])
            prereq_codes = [p.code for p in prereqs]
            learned_codes = [p.code for p in learned]
        result.append(
            LessonSummary(
                lesson_no=lesson["lesson_no"],
                title=lesson["title"],
                current_version=lesson["current_version"],
                version_count=count,
                prerequisite_codes=prereq_codes,
                learned_codes=learned_codes,
            )
        )
    return result


def get_lesson_detail(conn: sqlite3.Connection, lesson_no: int) -> LessonDetail:
    lesson = get_lesson_row(conn, lesson_no)
    rows = conn.execute(
        "SELECT * FROM versions WHERE lesson_id = ? ORDER BY version_no",
        (lesson["id"],),
    ).fetchall()
    return LessonDetail(
        lesson_no=lesson_no,
        title=lesson["title"],
        current_version=lesson["current_version"],
        versions=[
            version_summary(conn, row, lesson_no, lesson["current_version"]) for row in rows
        ],
    )


def get_version(conn: sqlite3.Connection, lesson_no: int, version_no: int) -> VersionOut:
    lesson = get_lesson_row(conn, lesson_no)
    version = get_version_row(conn, lesson["id"], version_no)
    return version_to_out(conn, version, lesson)
