"""Old-record consolidation ("compaction") and the report fast path.

Covers the behaviours asked for:

* a freshly upgraded old database accepts reads/reports before any
  consolidation has happened, and un-consolidated reports still count;
* consolidation is resumable after a simulated restart (watermark persisted);
* ``known_points`` is identical before, during and after consolidation;
* the report lookup no longer grows with the number of old records once the
  student is consolidated;
* two reports racing to teach the same not-yet-known point: only the first
  committed one lists it as newly learned;
* resetting demo data forgets all pre-reset knowledge and consolidation state.
"""

from __future__ import annotations

import importlib
import sqlite3
import threading

import pytest

from app.models import KnowledgePointIn, ProgressIn, VersionIn


def _fresh_db(tmp_path, monkeypatch, name="compact.db"):
    db_path = tmp_path / name
    monkeypatch.setenv("POTTERY_DB_PATH", str(db_path))
    monkeypatch.setenv("POTTERY_SEED", "0")
    monkeypatch.setenv("POTTERY_COMPACT", "0")
    from app import db as db_module

    importlib.reload(db_module)
    conn = db_module.connect()
    db_module.init_db(conn)
    return db_module, conn, str(db_path)


def _catalog(conn, module):
    """Lessons 1..4, each teaching a distinct code, plus a target lesson."""
    from app import catalog

    with module.transaction(conn):
        for lesson_no in range(1, 5):
            catalog.create_lesson(conn, lesson_no, f"课 {lesson_no}")
            catalog.publish_version(
                conn,
                lesson_no,
                VersionIn(
                    body="v1",
                    learned=[KnowledgePointIn(code=f"k{lesson_no}", label=f"K{lesson_no}")],
                ),
            )
        catalog.create_lesson(conn, 5, "目标")
        catalog.publish_version(
            conn,
            5,
            VersionIn(
                body="v1",
                prerequisites=[KnowledgePointIn(code="k4", label="K4")],
                learned=[KnowledgePointIn(code="done", label="完成")],
            ),
        )


def _report(module, conn, student, lesson_no, version_no=1):
    from app import progress

    return progress.report_progress(
        conn, student, ProgressIn(lesson_no=lesson_no, version_no=version_no)
    )[0]


def _add_old_records(module, conn, student, count):
    """Give ``student`` ``count`` distinct historical reports on lessons 1..4.

    Each new report needs its own (lesson, version), so the helper publishes a
    fresh version of one of the four lessons before inserting the progress row
    directly (no need to recompute knowledge for the fixture).
    """
    from app import catalog
    from app.models import VersionIn as VI

    inserted = 0
    lesson_no = 1
    while inserted < count:
        with module.transaction(conn):
            catalog.publish_version(
                conn,
                lesson_no,
                VI(
                    body="more",
                    learned=[KnowledgePointIn(code=f"k{lesson_no}", label=f"K{lesson_no}")],
                ),
            )
            row = catalog.get_lesson_row(conn, lesson_no)
            version_no = row["current_version"]
            conn.execute(
                "INSERT INTO progress (student, lesson_id, version_no, is_late) "
                "VALUES (?, ?, ?, 0)",
                (student, row["id"], version_no),
            )
            from app import compaction

            compaction.enqueue(conn, student)
        inserted += 1
        lesson_no = lesson_no % 4 + 1


def test_upgraded_db_serves_and_counts_uncompacted_records(tmp_path, monkeypatch):
    """An old database (no summary tables/watermark) reads correctly at once."""
    db_module, conn, path = _fresh_db(tmp_path, monkeypatch)
    try:
        _catalog(conn, db_module)
        from app import catalog, progress

        # Simulate a pre-upgrade database: old progress rows exist but the
        # consolidation tables are empty.
        with db_module.transaction(conn):
            for lesson_no in (1, 2):
                row = catalog.get_lesson_row(conn, lesson_no)
                conn.execute(
                    "INSERT INTO progress (student, lesson_id, version_no, is_late) "
                    "VALUES ('old', ?, 1, 0)",
                    (row["id"],),
                )
        assert conn.execute("SELECT COUNT(*) FROM student_knowledge").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM student_compaction").fetchone()[0] == 0

        known = progress.known_points(conn, "old")
        assert [k.code for k in known] == ["k1", "k2"]

        # A new report while nothing is consolidated must still see k1/k2.
        result = _report(db_module, conn, "old", 3)
        assert [p.code for p in result.newly_learned] == ["k3"]

        # Run one compaction batch: existing rows are folded and the next
        # report reads from the summary.
        from app import compaction

        with db_module.transaction(conn):
            compaction.bootstrap_queue(conn)
        stats = compaction.compact_pending(conn, batch_size=10)
        assert stats["records"] == 3
        assert compaction.watermark(conn, "old") == 3
        result = _report(db_module, conn, "old", 4)
        assert [p.code for p in result.newly_learned] == ["k4"]
        assert {k.code for k in progress.known_points(conn, "old")} == {
            "k1",
            "k2",
            "k3",
            "k4",
        }
    finally:
        conn.close()


def test_known_points_identical_before_during_after_compaction(tmp_path, monkeypatch):
    db_module, conn, path = _fresh_db(tmp_path, monkeypatch)
    try:
        _catalog(conn, db_module)
        from app import compaction, progress

        _add_old_records(db_module, conn, "ann", 9)
        before = [(k.code, k.learned_from.lesson_no, k.learned_from.version_no)
                  for k in progress.known_points(conn, "ann")]

        # Partially compact, then compare: above-watermark rows are merged.
        compaction.compact_student_batch(conn, "ann", batch_size=4)
        assert compaction.watermark(conn, "ann") == 4
        during = [(k.code, k.learned_from.lesson_no, k.learned_from.version_no)
                  for k in progress.known_points(conn, "ann")]
        assert during == before

        # Finish from a *new* connection, simulating a process restart.
        conn.close()
        conn = db_module.connect()
        stats = compaction.compact_pending(conn, batch_size=4)
        assert stats["records"] == 5
        after = [(k.code, k.learned_from.lesson_no, k.learned_from.version_no)
                 for k in progress.known_points(conn, "ann")]
        assert after == before

        # Watermark is durable and there is nothing left to fold.
        assert compaction.watermark(conn, "ann") == 9
        assert compaction.pending_student(conn) is None
    finally:
        conn.close()


def test_interrupted_compaction_resumes_without_reprocessing(tmp_path, monkeypatch):
    db_module, conn, path = _fresh_db(tmp_path, monkeypatch)
    try:
        _catalog(conn, db_module)
        from app import compaction

        _add_old_records(db_module, conn, "ann", 6)
        assert compaction.compact_student_batch(conn, "ann", batch_size=2) == 2
        assert compaction.compact_student_batch(conn, "ann", batch_size=2) == 2
        assert compaction.watermark(conn, "ann") == 4

        # A crash before the next batch commits leaves watermark 4.
        conn.close()
        conn = db_module.connect()
        assert compaction.watermark(conn, "ann") == 4
        assert compaction.pending_student(conn) == "ann"

        # Restart drains only the remaining rows.
        assert compaction.compact_pending(conn, batch_size=10)["records"] == 2
        rows = conn.execute(
            "SELECT COUNT(*) FROM student_knowledge WHERE student='ann'"
        ).fetchone()[0]
        # Only distinct learned codes are stored, not one row per record.
        assert rows == 4
    finally:
        conn.close()


def test_compacted_report_cost_does_not_grow_with_history(tmp_path, monkeypatch):
    """With old records consolidated, the report lookup reads a fixed summary.

    VM-step counts for the knowledge probe are compared for a student with 20
    versus 200 historical reports.  The old implementation scanned every
    progress row, so it grew linearly; the fast path stays flat.
    """
    db_module, conn, path = _fresh_db(tmp_path, monkeypatch)
    try:
        _catalog(conn, db_module)
        from app import compaction, progress

        def steps(student, codes):
            counter = {"n": 0}

            def handler():
                counter["n"] += 1
                return 0

            conn.set_progress_handler(handler, 1)
            try:
                progress.known_codes_among(conn, student, set(codes))
            finally:
                conn.set_progress_handler(None, 0)
            return counter["n"]

        _add_old_records(db_module, conn, "small", 20)
        _add_old_records(db_module, conn, "large", 200)
        compaction.compact_pending(conn, batch_size=500)
        assert compaction.pending_student(conn) is None

        small = steps("small", ["k1", "k2", "k3", "k4", "fresh"])
        large = steps("large", ["k1", "k2", "k3", "k4", "fresh"])
        # Both are flat PK probes: the 10x longer history must not cost 10x.
        assert large < small * 2 + 50
        assert large < 500
    finally:
        conn.close()


def test_race_to_learn_same_point_only_first_reports_it(tmp_path, monkeypatch):
    db_module, conn, path = _fresh_db(tmp_path, monkeypatch)
    try:
        from app import catalog, progress
        from app.models import VersionIn as VI

        with db_module.transaction(conn):
            for lesson_no in (1, 2):
                catalog.create_lesson(conn, lesson_no, f"课 {lesson_no}")
                catalog.publish_version(
                    conn,
                    lesson_no,
                    VI(
                        body="v1",
                        learned=[KnowledgePointIn(code="shared", label="共享")],
                    ),
                )

        barrier = threading.Barrier(2)
        results: dict[int, list[str]] = {}
        errors: list[Exception] = []

        def worker(lesson_no):
            local = db_module.connect()
            try:
                barrier.wait(timeout=5)
                out = progress.report_progress(
                    local, "ann", ProgressIn(lesson_no=lesson_no, version_no=1)
                )[0]
                results[lesson_no] = [p.code for p in out.newly_learned]
            except Exception as exc:  # pragma: no cover - surfaced via assert
                errors.append(exc)
            finally:
                local.close()

        threads = [threading.Thread(target=worker, args=(n,)) for n in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert not errors
        # Exactly one report — the one whose write transaction committed first
        # — claims the point; the other sees it as already known.
        assert sorted(results.values()) == [[], ["shared"]]
    finally:
        conn.close()


def test_compacted_citation_still_points_at_earliest_report(tmp_path, monkeypatch):
    db_module, conn, path = _fresh_db(tmp_path, monkeypatch)
    try:
        from app import catalog, compaction, progress

        with db_module.transaction(conn):
            catalog.create_lesson(conn, 1, "拉坯")
            catalog.publish_version(
                conn, 1, VersionIn(body="v1", learned=[KnowledgePointIn(code="a", label="A")])
            )
            catalog.publish_version(
                conn,
                1,
                VersionIn(
                    body="v2",
                    learned=[KnowledgePointIn(code="a", label="A"),
                             KnowledgePointIn(code="b", label="B")],
                ),
            )
        _report(db_module, conn, "ann", 1, 1)
        _report(db_module, conn, "ann", 1, 2)
        compaction.compact_pending(conn)

        citations = {
            k.code: (k.learned_from.lesson_no, k.learned_from.version_no)
            for k in progress.known_points(conn, "ann")
        }
        assert citations == {"a": (1, 1), "b": (1, 2)}
    finally:
        conn.close()


def test_demo_seed_forgets_pre_reset_knowledge_and_watermark(tmp_path, monkeypatch):
    db_module, conn, path = _fresh_db(tmp_path, monkeypatch)
    try:
        from app import compaction, progress, seed

        _catalog(conn, db_module)
        _add_old_records(db_module, conn, "ann", 5)
        compaction.compact_pending(conn)
        assert compaction.watermark(conn, "ann") == 5

        with db_module.transaction(conn):
            seed.reset_and_seed(conn)

        assert compaction.watermark(conn, "ann") == 0
        assert progress.known_points(conn, "ann") == []
        # Seeded rows themselves are queued for consolidation.
        queued = {
            row[0]
            for row in conn.execute("SELECT student FROM compaction_queue").fetchall()
        }
        assert "xiaoming" in queued
        # The seeded student's knowledge comes only from the reset demo rows.
        known = {k.code for k in progress.known_points(conn, "xiaoming")}
        assert "k1" not in known
        assert "wheel.pull" in known
    finally:
        conn.close()


def test_api_report_during_compaction_then_restart(tmp_path, monkeypatch):
    """API-level: reports work while records are un-consolidated, and after a
    restart (new connection + resumed compaction) the knowledge is intact."""
    db_path = tmp_path / "api.db"
    monkeypatch.setenv("POTTERY_DB_PATH", str(db_path))
    monkeypatch.setenv("POTTERY_SEED", "0")
    monkeypatch.setenv("POTTERY_COMPACT", "0")

    import importlib

    from fastapi.testclient import TestClient

    from app import db as db_module
    from app import main as main_module

    importlib.reload(db_module)
    importlib.reload(main_module)

    def publish(client, lesson_no, learned, prereqs=None):
        return client.post(
            f"/lessons/{lesson_no}/versions",
            json={
                "body": "v",
                "prerequisites": [{"code": c, "label": c} for c in (prereqs or [])],
                "learned": [{"code": c, "label": c} for c in learned],
            },
        )

    with TestClient(main_module.app) as client:
        for lesson_no in range(1, 4):
            client.post("/lessons", json={"lesson_no": lesson_no, "title": f"L{lesson_no}"})
        publish(client, 1, ["a"])
        publish(client, 2, ["b"], prereqs=["a"])
        publish(client, 3, ["c"], prereqs=["b"])

        first = client.post(
            "/students/ann/progress", json={"lesson_no": 1, "version_no": 1}
        )
        assert first.status_code == 201
        assert [p["code"] for p in first.json()["newly_learned"]] == ["a"]

        # Simulate an old database that has not been consolidated at all.
        conn = db_module.connect()
        try:
            assert conn.execute("SELECT COUNT(*) FROM student_knowledge").fetchone()[0] == 0
        finally:
            conn.close()

        # Mid-"compaction" (still zero rows folded) the report sees old records.
        second = client.post(
            "/students/ann/progress", json={"lesson_no": 2, "version_no": 1}
        )
        assert [p["code"] for p in second.json()["newly_learned"]] == ["b"]

    # Restart: new app lifespan, then consolidate from scratch and read again.
    importlib.reload(main_module)
    with TestClient(main_module.app) as client:
        history = client.get("/students/ann/progress").json()
        assert history["known_codes"] == ["a", "b"]
        comp = db_module.connect()
        try:
            from app import compaction

            compaction.compact_pending(comp)
            assert compaction.pending_student(comp) is None
        finally:
            comp.close()
        after = client.get("/students/ann/progress").json()
        assert after["known_codes"] == history["known_codes"]
        third = client.post(
            "/students/ann/progress", json={"lesson_no": 3, "version_no": 1}
        )
        assert [p["code"] for p in third.json()["newly_learned"]] == ["c"]
        # Re-report remains idempotent after consolidation.
        repeat = client.post(
            "/students/ann/progress", json={"lesson_no": 1, "version_no": 1}
        )
        assert repeat.status_code == 200
        assert repeat.json()["newly_learned"] == []


def test_failed_batch_rolls_back_summary_and_watermark(tmp_path, monkeypatch):
    """A crash inside a batch (before the watermark write commits) leaves the
    summary untouched, so a restart can redo the batch cleanly."""
    db_module, conn, path = _fresh_db(tmp_path, monkeypatch)
    try:
        _catalog(conn, db_module)
        _add_old_records(db_module, conn, "ann", 3)
        from app import compaction

        conn.execute(
            """
            CREATE TRIGGER fail_watermark BEFORE INSERT ON student_compaction
            BEGIN SELECT RAISE(ABORT, 'simulated crash'); END
            """
        )
        with pytest.raises(sqlite3.IntegrityError):
            compaction.compact_student_batch(conn, "ann", batch_size=2)
        # Nothing from the failed batch survived.
        assert conn.execute("SELECT COUNT(*) FROM student_knowledge").fetchone()[0] == 0
        assert compaction.watermark(conn, "ann") == 0
        assert compaction.pending_student(conn) == "ann"

        conn.execute("DROP TRIGGER fail_watermark")
        assert compaction.compact_pending(conn)["records"] == 3
        assert compaction.watermark(conn, "ann") == 3
        assert conn.execute("SELECT COUNT(*) FROM student_knowledge").fetchone()[0] == 3
    finally:
        conn.close()


def _legacy_known(conn, student):
    """The original full-scan implementation, kept as an oracle."""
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
    known = {}
    for row in rows:
        known.setdefault(
            row["code"],
            (row["label"], row["lesson_no"], row["version_no"], row["reported_at"]),
        )
    return known


def _legacy_newly(conn, student, learned_codes):
    return [code for code in learned_codes if code not in _legacy_known(conn, student)]


@pytest.mark.parametrize("seed", range(6))
def test_compaction_matches_legacy_oracle(tmp_path, monkeypatch, seed):
    """Random catalogs/histories: summary + watermark equals a full scan."""
    import random

    rng = random.Random(seed)
    db_module, conn, path = _fresh_db(tmp_path, monkeypatch, name=f"oracle{seed}.db")
    try:
        from app import catalog, compaction, progress

        codes = [f"c{i}" for i in range(8)]
        with db_module.transaction(conn):
            for lesson_no in range(1, 5):
                catalog.create_lesson(conn, lesson_no, f"L{lesson_no}")
                for _ in range(rng.randint(1, 3)):
                    learned = rng.sample(codes, rng.randint(1, 3))
                    catalog.publish_version(
                        conn,
                        lesson_no,
                        VersionIn(
                            body="v",
                            learned=[
                                KnowledgePointIn(code=c, label=f"{c}-v") for c in learned
                            ],
                        ),
                    )

        # Random report history, including repeats of the same code in a
        # later version and re-reports of an already-read version.
        for _ in range(40):
            lesson_no = rng.randint(1, 4)
            row = catalog.get_lesson_row(conn, lesson_no)
            version_no = rng.randint(1, row["current_version"])
            try:
                with db_module.transaction(conn):
                    progress.report_progress_locked(
                        conn, "ann", ProgressIn(lesson_no=lesson_no, version_no=version_no)
                    )
            except sqlite3.IntegrityError:
                pass  # duplicate (lesson, version): ignore

        expected = _legacy_known(conn, "ann")

        def snapshot_known():
            return {
                k.code: (
                    k.label,
                    k.learned_from.lesson_no,
                    k.learned_from.version_no,
                    k.learned_from.reported_at,
                )
                for k in progress.known_points(conn, "ann")
            }

        assert snapshot_known() == expected
        order_before = [k.code for k in progress.known_points(conn, "ann")]

        # Fold in small random batches, checking equivalence at each step.
        while compaction.pending_student(conn) is not None:
            student = compaction.pending_student(conn)
            compaction.compact_student_batch(conn, student, batch_size=rng.randint(1, 3))
            assert snapshot_known() == expected

        assert [k.code for k in progress.known_points(conn, "ann")] == order_before
        assert expected  # history was non-empty
    finally:
        conn.close()


def test_background_compactor_thread_drains_queue(tmp_path, monkeypatch):
    """Start/stop the daemon thread and confirm it folds queued rows."""
    import time

    db_path = tmp_path / "thread.db"
    monkeypatch.setenv("POTTERY_DB_PATH", str(db_path))
    monkeypatch.setenv("POTTERY_SEED", "0")
    monkeypatch.setenv("POTTERY_COMPACT", "1")
    monkeypatch.setenv("POTTERY_COMPACT_BATCH", "2")
    monkeypatch.setenv("POTTERY_COMPACT_INTERVAL", "0.02")

    from app import db as db_module

    importlib.reload(db_module)
    conn = db_module.connect()
    db_module.init_db(conn)
    try:
        _catalog(conn, db_module)
        _add_old_records(db_module, conn, "ann", 5)
        from app import compaction

        worker = compaction.Compactor()
        worker.start()
        try:
            deadline = time.time() + 10
            while time.time() < deadline:
                if compaction.pending_student(conn) is None and compaction.watermark(conn, "ann") == 5:
                    break
                time.sleep(0.02)
            assert compaction.watermark(conn, "ann") == 5
            assert conn.execute(
                "SELECT COUNT(*) FROM compaction_queue"
            ).fetchone()[0] == 0
        finally:
            worker.stop()
            assert worker._thread is None
    finally:
        conn.close()


def test_large_versions_stay_under_sqlite_variable_limit(tmp_path, monkeypatch):
    """A version teaching 1500 codes exceeds the conservative 999-param limit
    if not chunked; the report must still work and stay correct."""
    db_module, conn, path = _fresh_db(tmp_path, monkeypatch, name="wide.db")
    try:
        from app import catalog, progress

        wide = [f"w{i:04d}" for i in range(1500)]
        with db_module.transaction(conn):
            catalog.create_lesson(conn, 1, "宽")
            catalog.publish_version(
                conn,
                1,
                VersionIn(
                    body="v1",
                    learned=[KnowledgePointIn(code=c, label=c) for c in wide],
                ),
            )
        first = _report(db_module, conn, "ann", 1)
        assert len(first.newly_learned) == 1500
        # Report a second version that overlaps the first: nothing is new.
        with db_module.transaction(conn):
            catalog.publish_version(
                conn,
                1,
                VersionIn(
                    body="v2",
                    learned=[KnowledgePointIn(code=c, label=c) for c in wide],
                ),
            )
        second = _report(db_module, conn, "ann", 1, 2)
        assert second.newly_learned == []
    finally:
        conn.close()
