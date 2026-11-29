"""FastAPI application.

Run with ``uvicorn app.main:app``.  Interactive docs: ``/docs``.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import catalog, compaction, planner, progress
from .db import connect, init_db, read_snapshot, transaction
from .errors import ServiceError
from .models import (
    ContentOut,
    ErrorOut,
    HealthOut,
    KnowledgeOut,
    LessonCreateIn,
    LessonDetail,
    LessonSummary,
    ProgressHistoryOut,
    ProgressIn,
    ProgressOut,
    RecommendationIn,
    RecommendationOut,
    VersionIn,
    VersionOut,
)
from .seed import reset_and_seed, seed_if_requested

API_TAGS = [
    {"name": "catalog", "description": "课稿目录、版本与正文（编辑发布新版本）。"},
    {"name": "progress", "description": "学员按实际读过的版次报读完（允许迟报旧稿）。"},
    {"name": "recommendation", "description": "基于同一提交状态的最短补读顺序。"},
    {"name": "ops", "description": "健康检查与演示数据。"},
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = connect()
    init_db(conn)
    seed_if_requested(conn)
    # Queue students whose records predate the queue (upgraded databases).
    with transaction(conn):
        compaction.bootstrap_queue(conn)
    conn.close()
    # Consolidate old progress records in the background.  The API is ready
    # immediately: reports merge not-yet-compacted rows at read time, so an
    # upgraded database or a mid-compaction restart accepts requests at once.
    compactor = compaction.Compactor()
    compactor.start()
    try:
        yield
    finally:
        compactor.stop()


app = FastAPI(
    title="陶艺课程补读规划 API",
    version="1.0.0",
    summary="课稿按版本发布；迟报旧稿只计旧稿教过的知识；按现行课稿给出最短补读顺序。",
    description=(
        "在 `/docs` 里依次尝试：\n\n"
        "1. `POST /lessons` 建课（最多 16 节），`POST /lessons/{lesson_no}/versions` 发布首版与新版。\n"
        "2. `GET /lessons/{lesson_no}/content` 取现行正文。\n"
        "3. 编辑发新版后，学员仍可用 `POST /students/{student}/progress` 的 `version_no` 报旧稿读完，"
        "响应会标出 `is_late`，且只把旧稿教过的知识点计入。\n"
        "4. `POST /recommendations` 给目标课，列出按课号+版次的最短补读顺序；无解时在 "
        "`missing_prerequisites` 里列出补不到的知识点。\n\n"
        "推荐响应里的 `snapshot` 给出本次读取的课稿/已读记录最大行号，用于证明一次推荐只基于"
        "一个已提交状态。\n\n"
        "演示数据：`docker compose up` 后已自动写入 8 节课共 10 个版本（含一节有 3 个版本的课）和学员 "
        "`xiaoming`；也可 `POST /demo/seed` 手动重置。"
    ),
    openapi_tags=API_TAGS,
    lifespan=lifespan,
)


@app.exception_handler(ServiceError)
async def service_error_handler(request: Request, exc: ServiceError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content=ErrorOut(error={"code": exc.code, "message": exc.message}).model_dump(),
    )


@app.exception_handler(sqlite3.IntegrityError)
async def integrity_error_handler(request: Request, exc: sqlite3.IntegrityError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content=ErrorOut(
            error={"code": "conflict", "message": f"数据约束冲突：{exc}"}
        ).model_dump(),
    )


def get_conn() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()

Conn = Depends(get_conn)


# --------------------------------------------------------------------------
# ops
# --------------------------------------------------------------------------


@app.get("/health", response_model=HealthOut, tags=["ops"])
def health() -> HealthOut:
    return HealthOut(
        status="ok",
        database=os.environ.get("POTTERY_DB_PATH", "data/pottery.db"),
        seed_demo=os.environ.get("POTTERY_SEED", "1") not in {"0", "false", "False"},
    )


@app.post("/demo/seed", tags=["ops"], summary="重置并写入演示课程与学员 xiaoming")
def demo_seed(conn: sqlite3.Connection = Conn) -> dict:
    with transaction(conn):
        counts = reset_and_seed(conn)
    return {"status": "seeded", **counts}


# --------------------------------------------------------------------------
# catalog
# --------------------------------------------------------------------------


@app.post(
    "/lessons",
    response_model=LessonSummary,
    status_code=201,
    tags=["catalog"],
    summary="新建课程（课号 1–16，超过 16 节拒绝）",
)
def create_lesson(payload: LessonCreateIn, conn: sqlite3.Connection = Conn) -> LessonSummary:
    # BEGIN IMMEDIATE makes the "is there a free lesson number / is the catalog
    # full" check and the insert one atomic step.
    with transaction(conn):
        lesson = catalog.create_lesson(conn, payload.lesson_no, payload.title)
        summary = next(
            item for item in catalog.list_lessons(conn) if item.lesson_no == lesson["lesson_no"]
        )
    return summary


@app.get("/lessons", response_model=list[LessonSummary], tags=["catalog"], summary="课程目录")
def list_lessons(conn: sqlite3.Connection = Conn) -> list[LessonSummary]:
    with read_snapshot(conn):
        return catalog.list_lessons(conn)


@app.get(
    "/lessons/{lesson_no}",
    response_model=LessonDetail,
    tags=["catalog"],
    summary="课程详情与全部历史版本摘要",
)
def lesson_detail(lesson_no: int, conn: sqlite3.Connection = Conn) -> LessonDetail:
    with read_snapshot(conn):
        return catalog.get_lesson_detail(conn, lesson_no)


@app.post(
    "/lessons/{lesson_no}/versions",
    response_model=VersionOut,
    status_code=201,
    tags=["catalog"],
    summary="编辑发布新版（版次自增，可传 expected_current_version 做乐观锁）",
)
def publish_version(
    lesson_no: int, payload: VersionIn, conn: sqlite3.Connection = Conn
) -> VersionOut:
    # BEGIN IMMEDIATE serializes the version-number allocation and the
    # optimistic-lock check against concurrent editors.
    with transaction(conn):
        version = catalog.publish_version(conn, lesson_no, payload)
        lesson = catalog.get_lesson_row(conn, lesson_no)
        return catalog.version_to_out(conn, version, lesson)


@app.get(
    "/lessons/{lesson_no}/versions",
    response_model=LessonDetail,
    tags=["catalog"],
    summary="历史版本列表（含每版知识点编号）",
)
def list_versions(lesson_no: int, conn: sqlite3.Connection = Conn) -> LessonDetail:
    with read_snapshot(conn):
        return catalog.get_lesson_detail(conn, lesson_no)


@app.get(
    "/lessons/{lesson_no}/versions/{version_no}",
    response_model=VersionOut,
    tags=["catalog"],
    summary="取指定版次全文（含已被取代的旧稿）",
)
def get_version(
    lesson_no: int, version_no: int, conn: sqlite3.Connection = Conn
) -> VersionOut:
    with read_snapshot(conn):
        return catalog.get_version(conn, lesson_no, version_no)


@app.get(
    "/lessons/{lesson_no}/content",
    response_model=ContentOut,
    tags=["catalog"],
    summary="取现行正文（当前版）",
)
def get_content(lesson_no: int, conn: sqlite3.Connection = Conn) -> ContentOut:
    with read_snapshot(conn):
        return catalog.get_current_content(conn, lesson_no)


# --------------------------------------------------------------------------
# progress
# --------------------------------------------------------------------------


@app.post(
    "/students/{student}/progress",
    response_model=ProgressOut,
    status_code=201,
    tags=["progress"],
    summary="学员按实读版次报读完；旧稿迟报标 is_late 且只计旧稿知识点",
)
def report(
    student: str, payload: ProgressIn, conn: sqlite3.Connection = Conn
) -> JSONResponse:
    result, created = progress.report_progress(conn, student, payload)
    return JSONResponse(
        status_code=201 if created else 200,
        content=result.model_dump(mode="json"),
    )


@app.get(
    "/students/{student}/progress",
    response_model=ProgressHistoryOut,
    tags=["progress"],
    summary="已读记录与当前知识总览",
)
def history(student: str, conn: sqlite3.Connection = Conn) -> ProgressHistoryOut:
    with read_snapshot(conn):
        return progress.get_history(conn, student)


@app.get(
    "/students/{student}/knowledge",
    response_model=KnowledgeOut,
    tags=["progress"],
    summary="当前已掌握知识点（只来自实际读过的版次）",
)
def knowledge(student: str, conn: sqlite3.Connection = Conn) -> KnowledgeOut:
    with read_snapshot(conn):
        history_out = progress.get_history(conn, student)
    return KnowledgeOut(
        student=student,
        known=history_out.known,
        known_codes=history_out.known_codes,
        progress=history_out.progress,
    )


# --------------------------------------------------------------------------
# recommendation
# --------------------------------------------------------------------------


@app.post(
    "/recommendations",
    response_model=RecommendationOut,
    tags=["recommendation"],
    summary="给定目标课，用现行课稿排出课数最少的补读顺序；无解时列出补不到的知识点",
)
def recommend(
    payload: RecommendationIn, conn: sqlite3.Connection = Conn
) -> RecommendationOut:
    # One read snapshot for the catalog and the student's progress: the plan
    # can never mix a lesson version published after this request with a
    # progress row reported before it.
    with read_snapshot(conn):
        known = {k.code for k in progress.known_points(conn, payload.student)}
        previously: dict[int, list[int]] = {}
        for record in progress.progress_records(conn, payload.student):
            previously.setdefault(record.lesson_no, []).append(record.version_no)
        return planner.build_recommendation(
            conn, payload.student, payload.target_lesson_no, known, previously
        )
