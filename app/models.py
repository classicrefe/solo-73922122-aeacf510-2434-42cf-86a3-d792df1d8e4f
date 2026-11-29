"""Pydantic request/response schemas.

The OpenAPI document generated from these models is the primary testing UI at
``/docs``; examples are therefore kept realistic and in Chinese.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CODE_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"


class KnowledgePointIn(BaseModel):
    code: str = Field(
        ...,
        pattern=CODE_PATTERN,
        description="稳定知识点编号，跨版本复用；只能用小写字母、数字、点、下划线和连字符。",
        examples=["wheel.pull"],
    )
    label: str = Field(..., min_length=1, max_length=200, examples=["提拉坯壁"])

    @field_validator("label")
    @classmethod
    def strip_label(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("label 不能为空")
        return value


class KnowledgePoint(BaseModel):
    code: str
    label: str
    version_no: int = Field(..., description="定义该知识点时所处的课稿版次。")
    lesson_no: int | None = Field(None, description="知识点所属课号；在跨课清单中出现。")

    model_config = ConfigDict(from_attributes=True)


class VersionIn(BaseModel):
    body: str = Field(
        ...,
        min_length=1,
        max_length=50_000,
        description="本版正文。",
        examples=["本课讲解拉坯成筒与提壁。先复习定中心……"],
    )
    note: str = Field("", max_length=500, description="编辑备注，便于识别版本差异。")
    prerequisites: list[KnowledgePointIn] = Field(
        default_factory=list,
        description="读前须懂。每次发版都完整声明，不自动继承上一版。",
    )
    learned: list[KnowledgePointIn] = Field(
        ...,
        min_length=1,
        description="读完可学到。迟报旧稿时只按旧稿这里列出的知识点计入。",
    )
    expected_current_version: int | None = Field(
        None,
        description="可选乐观锁：应等于当前版号（尚无版本时用 0）。不匹配返回 409。",
    )

    @model_validator(mode="after")
    def validate_points(self) -> VersionIn:
        prereq_codes = [point.code for point in self.prerequisites]
        learned_codes = [point.code for point in self.learned]
        if len(prereq_codes) != len(set(prereq_codes)):
            raise ValueError("prerequisites 中知识点编号重复")
        if len(learned_codes) != len(set(learned_codes)):
            raise ValueError("learned 中知识点编号重复")
        overlap = sorted(set(prereq_codes) & set(learned_codes))
        if overlap:
            raise ValueError(f"同一知识点不能既要求已懂又作为本版新学：{', '.join(overlap)}")
        return self


class VersionOut(BaseModel):
    lesson_no: int
    version_no: int
    title: str
    body: str
    note: str
    is_current: bool
    created_at: str
    prerequisites: list[KnowledgePoint]
    learned: list[KnowledgePoint]


class VersionSummary(BaseModel):
    lesson_no: int
    version_no: int
    is_current: bool
    note: str
    created_at: str
    prerequisite_codes: list[str]
    learned_codes: list[str]


class ContentOut(BaseModel):
    lesson_no: int
    title: str
    version_no: int
    is_current: bool
    body: str
    note: str
    created_at: str
    prerequisites: list[KnowledgePoint]
    learned: list[KnowledgePoint]


class LessonCreateIn(BaseModel):
    lesson_no: int | None = Field(
        None,
        ge=1,
        le=16,
        description="课号 1–16；省略时取当前最小空号。最多 16 节课。",
        examples=[15],
    )
    title: str = Field(..., min_length=1, max_length=200, examples=["釉下彩绘"])

    @field_validator("title")
    @classmethod
    def strip_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("title 不能为空")
        return value


class LessonSummary(BaseModel):
    lesson_no: int
    title: str
    current_version: int | None
    version_count: int
    prerequisite_codes: list[str]
    learned_codes: list[str]


class LessonDetail(BaseModel):
    lesson_no: int
    title: str
    current_version: int | None
    versions: list[VersionSummary]


class ProgressIn(BaseModel):
    lesson_no: int = Field(..., ge=1, le=16, examples=[3])
    version_no: int = Field(
        ...,
        ge=1,
        description="学员实际读完的版次，可以是已被新版取代的旧稿。",
        examples=[1],
    )


class SourceRef(BaseModel):
    lesson_no: int
    version_no: int
    reported_at: str


class KnownPoint(BaseModel):
    code: str
    label: str
    learned_from: SourceRef


class ProgressRecord(BaseModel):
    lesson_no: int
    version_no: int
    reported_at: str
    is_late: bool
    learned_codes: list[str]


class KnowledgeOut(BaseModel):
    student: str
    known: list[KnownPoint]
    known_codes: list[str]
    progress: list[ProgressRecord]


class SnapshotOut(BaseModel):
    catalog_revision: int = Field(
        ..., description="本次推荐所读课稿的最大版本行号，便于核对推荐基于哪一提交状态。"
    )
    progress_revision: int = Field(
        ..., description="本次推荐所读已读记录的最大行号，便于核对推荐基于哪一提交状态。"
    )
    captured_at: str


class ProgressOut(BaseModel):
    student: str
    lesson_no: int
    version_no: int
    is_late: bool
    current_version_no: int
    already_reported: bool
    learned_from_version: list[KnowledgePoint]
    newly_learned: list[KnowledgePoint]
    reported_at: str
    snapshot: SnapshotOut | None = None


class ProgressHistoryOut(BaseModel):
    student: str
    progress: list[ProgressRecord]
    known: list[KnownPoint]
    known_codes: list[str]


class PlanStep(BaseModel):
    step: int
    lesson_no: int
    version_no: int
    title: str
    prerequisites: list[KnowledgePoint]
    teaches: list[KnowledgePoint]
    newly_learned_codes: list[str] = Field(
        ..., description="读完本步后相对此前知识新增的编号。"
    )
    previously_read_version_nos: list[int]
    is_reread: bool
    is_new_lesson: bool


class MissingPrerequisite(BaseModel):
    code: str
    label: str
    reason: Literal[
        "never_taught_by_current_lessons",
        "blocked_by_unmet_prerequisites",
    ]
    taught_by: list[str] = Field(
        default_factory=list,
        description="当前课稿中会教该知识点的课号+版次；空表示现行课完全不教。",
    )
    blocked_by: list[str] = Field(
        default_factory=list,
        description="根因知识点编号：现行课无人可教，因而补不到。",
    )


class RecommendationIn(BaseModel):
    student: str = Field(..., min_length=1, max_length=64, examples=["xiaoming"])
    target_lesson_no: int = Field(..., ge=1, le=16, examples=[12])


class RecommendationOut(BaseModel):
    student: str
    target_lesson_no: int
    target_title: str
    target_version_no: int
    status: Literal["already_ready", "ok", "unsolvable"]
    target_prerequisites: list[KnowledgePoint]
    known_before: list[str]
    plan: list[PlanStep]
    missing_prerequisites: list[MissingPrerequisite]
    snapshot: SnapshotOut


class HealthOut(BaseModel):
    status: str
    database: str
    seed_demo: bool


class ErrorBody(BaseModel):
    code: str
    message: str


class ErrorOut(BaseModel):
    error: ErrorBody
