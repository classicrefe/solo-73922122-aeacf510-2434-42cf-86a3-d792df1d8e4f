"""Incremental consolidation ("compaction") of old progress records.

Why
---
Every report has to answer one question: which of the points taught by the
version just read are still new to this student?  Answering it by expanding
every historical progress row costs O(records read).  After a student's old
records are consolidated we instead keep one row per known code in
``student_knowledge``; the report then only probes the handful of codes that
the reported version teaches.

Watermark
---------
``student_compaction.watermark_progress_id`` is the largest ``progress.id``
whose rows have been folded into ``student_knowledge``.  Rows *above* the
watermark are not yet compacted and are still merged at read time, so reports
stay correct while compaction runs, after an interrupted run, and on a freshly
upgraded old database (watermark 0 means "nothing compacted yet").

Each batch folds its records and advances the watermark in a single
``BEGIN IMMEDIATE`` transaction.  A crash rolls both back, so the next process
simply resumes from the last committed watermark; a batch never sees a
half-written summary.  Because the batch reads and writes inside the same
write transaction, a concurrent ``/demo/seed`` reset (which deletes progress
and summaries together) cannot be undone by a stale compactor.

The compactor runs as a daemon thread in the API process.  It can be disabled
with ``POTTERY_COMPACT=0`` (useful in tests); batch size and idle interval are
tunable with ``POTTERY_COMPACT_BATCH`` / ``POTTERY_COMPACT_INTERVAL``.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading

from .db import transaction

log = logging.getLogger("pottery.compaction")

DEFAULT_BATCH_SIZE = 200
DEFAULT_INTERVAL = 0.5
# Keep the per-batch ``IN (...)`` list far below SQLite's bound-variable limit
# (999 on conservative builds), even if an operator configures a huge batch.
MAX_BATCH_SIZE = 900


def enabled() -> bool:
    return os.environ.get("POTTERY_COMPACT", "1").lower() not in {"0", "false", "no"}


def _int_env(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _float_env(name: str, default: float, minimum: float) -> float:
    try:
        return max(minimum, float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def watermark(conn: sqlite3.Connection, student: str) -> int:
    row = conn.execute(
        "SELECT watermark_progress_id FROM student_compaction WHERE student = ?",
        (student,),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def enqueue(conn: sqlite3.Connection, student: str) -> None:
    """Mark a student as having records to fold (idempotent, O(1))."""
    conn.execute(
        "INSERT INTO compaction_queue (student) VALUES (?) ON CONFLICT (student) DO NOTHING",
        (student,),
    )


def bootstrap_queue(conn: sqlite3.Connection) -> None:
    """Seed the queue for databases written before the queue existed.

    Called once at startup inside a write transaction; afterwards reports keep
    the queue up to date, so the background loop never needs a full scan.
    """
    conn.execute(
        """
        INSERT INTO compaction_queue (student)
        SELECT latest.student
        FROM (SELECT student, MAX(id) AS max_id FROM progress GROUP BY student) latest
        LEFT JOIN student_compaction sc ON sc.student = latest.student
        WHERE latest.max_id > COALESCE(sc.watermark_progress_id, 0)
        ON CONFLICT (student) DO NOTHING
        """
    )


def pending_student(conn: sqlite3.Connection) -> str | None:
    """A queued student with records above the watermark, if any.

    A queue entry can be stale (the student was folded already or the demo
    data was reset); those are dropped here so the loop makes progress.  The
    re-check and delete happen under the write lock so a report that lands
    concurrently (and re-enqueues itself) is never lost.
    """
    while True:
        row = conn.execute(
            "SELECT student FROM compaction_queue ORDER BY enqueued_at, student LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        student = row[0]
        with transaction(conn):
            if _has_pending_rows(conn, student):
                return student
            conn.execute("DELETE FROM compaction_queue WHERE student = ?", (student,))


def _has_pending_rows(conn: sqlite3.Connection, student: str) -> bool:
    return (
        conn.execute(
            """
            SELECT 1 FROM progress
            WHERE student = ? AND id > ?
            LIMIT 1
            """,
            (student, watermark(conn, student)),
        ).fetchone()
        is not None
    )


def compact_student_batch(
    conn: sqlite3.Connection, student: str, batch_size: int = DEFAULT_BATCH_SIZE
) -> int:
    """Fold at most ``batch_size`` old rows for one student; return rows folded.

    The whole batch (summary upserts + watermark advance) is one write
    transaction, making the operation atomic and resumable after a crash.
    """
    with transaction(conn):
        start = watermark(conn, student)
        batch_size = max(1, min(batch_size, MAX_BATCH_SIZE))
        rows = conn.execute(
            """
            SELECT id, reported_at
            FROM progress
            WHERE student = ? AND id > ?
            ORDER BY id
            LIMIT ?
            """,
            (student, start, batch_size),
        ).fetchall()
        if not rows:
            return 0

        # Expand only the learned points of this batch.  For each code keep the
        # earliest report, matching the original "first report is cited" rule.
        ids = [row["id"] for row in rows]
        marks = ",".join("?" for _ in ids)
        point_rows = conn.execute(
            f"""
            SELECT kp.code, kp.label, kp.position, p.id AS progress_id,
                   p.reported_at, l.lesson_no, v.version_no
            FROM progress p
            JOIN lessons l  ON l.id = p.lesson_id
            JOIN versions v ON v.lesson_id = p.lesson_id AND v.version_no = p.version_no
            JOIN knowledge_points kp ON kp.version_id = v.id AND kp.kind = 'learned'
            WHERE p.id IN ({marks})
            ORDER BY p.reported_at, p.id, kp.position, kp.code
            """,
            ids,
        ).fetchall()

        for point in point_rows:
            conn.execute(
                """
                INSERT INTO student_knowledge
                    (student, code, label, lesson_no, version_no,
                     reported_at, source_progress_id, position)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (student, code) DO UPDATE SET
                    label = excluded.label,
                    lesson_no = excluded.lesson_no,
                    version_no = excluded.version_no,
                    reported_at = excluded.reported_at,
                    source_progress_id = excluded.source_progress_id,
                    position = excluded.position
                WHERE (excluded.reported_at, excluded.source_progress_id)
                    < (student_knowledge.reported_at, student_knowledge.source_progress_id)
                """,
                (
                    student,
                    point["code"],
                    point["label"],
                    point["lesson_no"],
                    point["version_no"],
                    point["reported_at"],
                    point["progress_id"],
                    point["position"],
                ),
            )

        new_watermark = max(ids)
        conn.execute(
            """
            INSERT INTO student_compaction (student, watermark_progress_id, updated_at)
            VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            ON CONFLICT (student) DO UPDATE SET
                watermark_progress_id = excluded.watermark_progress_id,
                updated_at = excluded.updated_at
            """,
            (student, new_watermark),
        )
        # Drop the queue entry only if it was not re-added by a report that
        # landed in this same batch window (reports re-enqueue on insert).
        if not _has_pending_rows(conn, student):
            conn.execute("DELETE FROM compaction_queue WHERE student = ?", (student,))
        return len(ids)


def compact_pending(
    conn: sqlite3.Connection,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_batches: int | None = None,
) -> dict[str, int]:
    """Run batches until no student has pending rows (or ``max_batches``)."""
    batches = 0
    records = 0
    while max_batches is None or batches < max_batches:
        student = pending_student(conn)
        if student is None:
            break
        folded = compact_student_batch(conn, student, batch_size)
        if folded == 0:  # pragma: no cover - pending_student said otherwise
            break
        batches += 1
        records += folded
    return {"batches": batches, "records": records}


class Compactor:
    """Daemon thread that keeps ``student_knowledge`` caught up.

    It polls the lightweight ``compaction_queue`` and sleeps ``interval``
    between empty ticks, so idle cost does not depend on history size.
    """

    def __init__(self, batch_size: int | None = None, interval: float | None = None):
        self.batch_size = min(
            batch_size or _int_env("POTTERY_COMPACT_BATCH", DEFAULT_BATCH_SIZE, 1),
            MAX_BATCH_SIZE,
        )
        self.interval = interval or _float_env("POTTERY_COMPACT_INTERVAL", DEFAULT_INTERVAL, 0.05)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not enabled() or self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="pottery-compactor", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _run(self) -> None:
        from .db import connect

        conn = connect()
        # Bound the work done per tick so a large backlog never holds the write
        # lock for long stretches; the next tick resumes from the watermark.
        batches_per_tick = max(1, 1000 // self.batch_size)
        try:
            while not self._stop.is_set():
                try:
                    stats = compact_pending(conn, self.batch_size, max_batches=batches_per_tick)
                except sqlite3.Error as exc:  # busy / locked: retry next tick
                    log.warning("compaction paused: %s", exc)
                    stats = {"batches": 0, "records": 0}
                except Exception:  # keep the daemon alive; surface the defect
                    log.exception("compaction failed; will retry")
                    stats = {"batches": 0, "records": 0}
                if stats["batches"] == 0:
                    self._stop.wait(self.interval)
        finally:
            conn.close()
