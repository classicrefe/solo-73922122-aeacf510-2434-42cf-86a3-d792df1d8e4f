"""A recommendation must read one committed catalog+progress state.

These tests exercise the SQLite read-snapshot helper directly: while a reader
transaction is open, another connection publishes a new version and reports
progress.  The reader must keep seeing the state it started from.
"""

from __future__ import annotations

import importlib

import pytest

from app.models import KnowledgePointIn, ProgressIn, VersionIn


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "snapshot.db"
    monkeypatch.setenv("POTTERY_DB_PATH", str(db_path))
    monkeypatch.setenv("POTTERY_SEED", "0")

    from app import db as db_module

    importlib.reload(db_module)
    conn = db_module.connect()
    db_module.init_db(conn)
    yield db_module, conn, str(db_path)
    conn.close()


def _seed(db_module, conn):
    from app import catalog, progress

    with db_module.transaction(conn):
        catalog.create_lesson(conn, 1, "基础")
        catalog.publish_version(
            conn,
            1,
            VersionIn(
                body="v1",
                learned=[KnowledgePointIn(code="a", label="A")],
            ),
        )
        catalog.create_lesson(conn, 2, "目标")
        catalog.publish_version(
            conn,
            2,
            VersionIn(
                body="v1",
                prerequisites=[KnowledgePointIn(code="a", label="A")],
                learned=[KnowledgePointIn(code="b", label="B")],
            ),
        )
        progress.report_progress_locked(
            conn, "ann", ProgressIn(lesson_no=1, version_no=1)
        )


def test_reader_snapshot_ignores_concurrent_publish(env):
    db_module, conn, _ = env
    _seed(db_module, conn)

    from app import catalog, planner, progress

    writer = db_module.connect()
    try:
        with db_module.read_snapshot(conn):
            known = {k.code for k in progress.known_points(conn, "ann")}
            prior = planner.load_candidates(conn)
            assert prior[1].version_no == 1

            # Another connection publishes v2 and adds a new report while the
            # reader is still open.
            with db_module.transaction(writer):
                catalog.publish_version(
                    writer,
                    1,
                    VersionIn(
                        body="v2",
                        learned=[
                            KnowledgePointIn(code="a", label="A"),
                            KnowledgePointIn(code="c", label="C"),
                        ],
                    ),
                )
                progress.report_progress_locked(
                    writer, "ann", ProgressIn(lesson_no=2, version_no=1)
                )

            # Same snapshot: still v1 and still the original knowledge.
            during = planner.load_candidates(conn)
            assert during[1].version_no == 1
            assert {k.code for k in progress.known_points(conn, "ann")} == known
            assert planner.snapshot(conn, "ann").catalog_revision == 2

        # A fresh snapshot sees the committed writes.
        with db_module.read_snapshot(conn):
            after = planner.load_candidates(conn)
            assert after[1].version_no == 2
            assert planner.snapshot(conn, "ann").catalog_revision == 3
    finally:
        writer.close()


def test_revision_ids_are_monotonic(env):
    db_module, conn, _ = env
    _seed(db_module, conn)

    from app import catalog
    from app.models import KnowledgePointIn, VersionIn

    with db_module.read_snapshot(conn):
        first = catalog.get_lesson_detail(conn, 1)

    with db_module.transaction(conn):
        catalog.publish_version(
            conn,
            1,
            VersionIn(body="v2", learned=[KnowledgePointIn(code="a", label="A")]),
        )
    with db_module.read_snapshot(conn):
        second = catalog.get_lesson_detail(conn, 1)

    assert [v.version_no for v in first.versions] == [1]
    assert [v.version_no for v in second.versions] == [1, 2]
    assert second.current_version == 2
