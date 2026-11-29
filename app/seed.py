"""Demo catalog used by ``docker compose up`` and ``POST /demo/seed``.

The fixture is deliberately shaped to exercise the three behaviours asked for:

* lesson 5 has three versions, so a late report of v1 earns only what v1 taught;
* lesson 6 requires a point added in lesson 5 v2, so the shortest make-up plan
  must re-read lesson 5's current version;
* lesson 8 requires a point no current lesson teaches, giving an unsolvable
  recommendation with an explicit gap.
"""

from __future__ import annotations

import os
import sqlite3

from . import catalog, progress
from .models import KnowledgePointIn, ProgressIn, VersionIn

LESSONS: list[tuple[int, str]] = [
    (1, "陶土与炼泥"),
    (2, "手工捏塑"),
    (3, "泥条盘筑"),
    (4, "拉坯：定中心"),
    (5, "拉坯：成筒与提壁"),
    (6, "修坯与接坯"),
    (7, "施釉基础"),
    (8, "釉料配制"),
]


def _kp(code: str, label: str) -> KnowledgePointIn:
    return KnowledgePointIn(code=code, label=label)


VERSIONS: list[tuple[int, str, str, list[KnowledgePointIn], list[KnowledgePointIn]]] = [
    (
        1,
        "第一版",
        "认识陶土：可塑性、含水率与颗粒级配。演示揉泥与菊花形炼泥，排出气泡。",
        [],
        [_kp("soil.basics", "判断陶土可塑性与含水率"), _kp("wedging", "菊花形揉泥排气")],
    ),
    (
        2,
        "第一版",
        "不借助轮盘，用拇指开孔、捏薄壁。讲解泥片接合的划痕与水膜。",
        [_kp("soil.basics", "判断陶土可塑性与含水率")],
        [_kp("pinch.basic", "捏塑开孔与均匀薄壁"), _kp("scoring", "划痕涂浆接合")],
    ),
    (
        3,
        "第一版",
        "搓条、盘筑、逐层压实。比较盘筑与捏塑的成型极限。",
        [_kp("wedging", "菊花形揉泥排气"), _kp("scoring", "划痕涂浆接合")],
        [_kp("coil.building", "泥条盘筑与层间压实")],
    ),
    (
        4,
        "第一版",
        "轮盘上的手臂支撑、找正与定中心。判断偏心与跳轮的成因。",
        [_kp("wedging", "菊花形揉泥排气")],
        [_kp("wheel.centering", "轮盘定中心")],
    ),
    (
        5,
        "第一版",
        "开孔、扩底、提壁的连续动作，保持壁厚均匀。",
        [_kp("wheel.centering", "轮盘定中心")],
        [_kp("wheel.pull", "拉坯成筒")],
    ),
    (
        6,
        "第一版",
        "半干状态下修底、修足，接坯前评估收缩差。",
        [_kp("wheel.pull", "拉坯成筒"), _kp("wheel.wall", "均匀提壁与壁厚控制")],
        [_kp("trimming", "修底修足与接坯")],
    ),
    (
        5,
        "第二版（补提壁）",
        "重写提壁章节：三次提拉的手势、指压位置与壁厚测量，补充常见塌壁原因。",
        [_kp("wheel.centering", "轮盘定中心")],
        [
            _kp("wheel.pull", "拉坯成筒"),
            _kp("wheel.wall", "均匀提壁与壁厚控制"),
        ],
    ),
    (
        5,
        "第三版（加修口）",
        "在第二版基础上增加修口与沿口回软，附干燥收缩对照表。",
        [_kp("wheel.centering", "轮盘定中心")],
        [
            _kp("wheel.pull", "拉坯成筒"),
            _kp("wheel.wall", "均匀提壁与壁厚控制"),
            _kp("wheel.rim", "修口与沿口回软"),
        ],
    ),
    (
        7,
        "第一版",
        "浸釉、荡釉与吹釉的适用场景，釉层厚薄对烧成的影响。",
        [_kp("trimming", "修底修足与接坯")],
        [_kp("glaze.basic", "施釉方法与釉层控制")],
    ),
    (
        8,
        "第一版",
        "长石、石英、高岭土配比与烧成温度曲线。开篇要求先完成釉料安全培训。",
        [
            _kp("glaze.basic", "施釉方法与釉层控制"),
            _kp("glaze.safety", "釉料粉尘与重金属安全"),
        ],
        [_kp("glaze.formula", "釉料配比与烧成曲线")],
    ),
]


def seed_demo(conn: sqlite3.Connection) -> dict[str, int]:
    """Insert the demo catalog and one student's history. Caller owns the tx."""
    for lesson_no, title in LESSONS:
        catalog.create_lesson(conn, lesson_no, title)
    for lesson_no, note, body, prereqs, learned in VERSIONS:
        catalog.publish_version(
            conn,
            lesson_no,
            VersionIn(body=body, note=note, prerequisites=prereqs, learned=learned),
        )

    # xiaoming read lesson 1 and lesson 4 promptly, then read lesson 5 v1 but
    # only reports it after v3 shipped: a late report that must not earn
    # wheel.wall / wheel.rim.
    progress.report_progress_locked(conn, "xiaoming", ProgressIn(lesson_no=1, version_no=1))
    progress.report_progress_locked(conn, "xiaoming", ProgressIn(lesson_no=4, version_no=1))
    progress.report_progress_locked(conn, "xiaoming", ProgressIn(lesson_no=5, version_no=1))
    return {
        "lessons": len(LESSONS),
        "versions": len(VERSIONS),
        "students": 1,
        "progress_rows": 3,
    }


def reset_and_seed(conn: sqlite3.Connection) -> dict[str, int]:
    conn.execute("DELETE FROM progress")
    conn.execute("DELETE FROM knowledge_points")
    conn.execute("DELETE FROM versions")
    conn.execute("DELETE FROM lessons")
    # Reset consolidation together with the records it summarises.  Progress
    # ids restart at 1, so a leftover watermark would wrongly skip the new
    # rows; leaving old summaries would credit knowledge the student no longer
    # has.  Same transaction as the reset, so a concurrent compactor can never
    # re-introduce pre-reset rows.
    conn.execute("DELETE FROM student_knowledge")
    conn.execute("DELETE FROM student_compaction")
    conn.execute("DELETE FROM compaction_queue")
    conn.execute("DELETE FROM sqlite_sequence WHERE name IN ('progress','knowledge_points','versions','lessons')")
    return seed_demo(conn)


def seed_if_requested(conn: sqlite3.Connection) -> None:
    if os.environ.get("POTTERY_SEED", "1").lower() in {"0", "false", "no"}:
        return
    empty = conn.execute("SELECT COUNT(*) AS n FROM lessons").fetchone()["n"] == 0
    if not empty:
        return
    from .db import transaction

    with transaction(conn):
        seed_demo(conn)
