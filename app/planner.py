"""Minimum-length make-up reading plan.

Model
-----
* The catalog offers one candidate per lesson: its *current* version.
  Re-reading a lesson whose older draft was already read is allowed when the
  new version teaches something the student still needs.
* A candidate is readable when every code in its own prerequisite list is
  already in the known set.
* Reading a candidate adds its *learned* codes to the known set.
* Plan length counts reading steps (one lesson version per step).

Algorithm
---------
The search state is the set of known codes.  With at most 16 lessons and
small knowledge sets, breadth-first search over reachable states is exact and
cheap.  BFS gives the minimum number of steps; deterministic ordering breaks
ties: new lessons before re-reads, then lower lesson number, then lower
version.

Unsatisfiable targets are explained by codes some current lesson teaches but
which the student cannot reach even after any amount of make-up reading —
usually because the teaching lesson needs a point no current lesson teaches.
The report names those root-cause codes.
"""

from __future__ import annotations

import sqlite3
from collections import deque
from dataclasses import dataclass

from .errors import ConflictError, NotFoundError
from .models import (
    KnowledgePoint,
    MissingPrerequisite,
    PlanStep,
    RecommendationOut,
)
from .snapshots import snapshot

MAX_SEARCH_STATES = 250_000


@dataclass(frozen=True)
class Candidate:
    lesson_no: int
    version_no: int
    title: str
    prereq_codes: tuple[str, ...]
    prereq_labels: dict[str, str]
    learned_codes: tuple[str, ...]
    learned_labels: dict[str, str]

    @property
    def learned_set(self) -> frozenset[str]:
        return frozenset(self.learned_codes)


def load_candidates(conn: sqlite3.Connection) -> dict[int, Candidate]:
    """One candidate per lesson: its current version."""
    rows = conn.execute(
        """
        SELECT l.lesson_no, l.title, v.id AS version_id, v.version_no
        FROM lessons l
        JOIN versions v ON v.lesson_id = l.id AND v.version_no = l.current_version
        ORDER BY l.lesson_no
        """
    ).fetchall()
    candidates: dict[int, Candidate] = {}
    for row in rows:
        point_rows = conn.execute(
            """
            SELECT kind, code, label FROM knowledge_points
            WHERE version_id = ?
            ORDER BY kind, position, code
            """,
            (row["version_id"],),
        ).fetchall()
        prereq = [(r["code"], r["label"]) for r in point_rows if r["kind"] == "prereq"]
        learned = [(r["code"], r["label"]) for r in point_rows if r["kind"] == "learned"]
        candidates[row["lesson_no"]] = Candidate(
            lesson_no=row["lesson_no"],
            version_no=row["version_no"],
            title=row["title"],
            prereq_codes=tuple(code for code, _ in prereq),
            prereq_labels=dict(prereq),
            learned_codes=tuple(code for code, _ in learned),
            learned_labels=dict(learned),
        )
    return candidates


def _prereq_rows(conn: sqlite3.Connection, version_id: int) -> list[tuple[str, str]]:
    return [
        (r["code"], r["label"])
        for r in conn.execute(
            "SELECT code, label FROM knowledge_points WHERE version_id = ? AND kind='prereq' "
            "ORDER BY position, code",
            (version_id,),
        ).fetchall()
    ]


def _target_row(conn: sqlite3.Connection, target_lesson_no: int) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT l.*, v.id AS version_id, v.version_no AS version_no
        FROM lessons l
        JOIN versions v ON v.lesson_id = l.id AND v.version_no = l.current_version
        WHERE l.lesson_no = ?
        """,
        (target_lesson_no,),
    ).fetchone()
    if row is not None:
        return row
    if conn.execute("SELECT 1 FROM lessons WHERE lesson_no = ?", (target_lesson_no,)).fetchone():
        raise ConflictError(f"目标课 {target_lesson_no} 尚无已发布课稿")
    raise NotFoundError(f"课号 {target_lesson_no} 不存在")


def _knowledge_points(
    codes: tuple[str, ...], labels: dict[str, str], lesson_no: int, version_no: int
) -> list[KnowledgePoint]:
    return [
        KnowledgePoint(code=code, label=labels[code], version_no=version_no, lesson_no=lesson_no)
        for code in codes
    ]


def _closure(candidates: dict[int, Candidate], known: set[str]) -> set[str]:
    """Maximal knowledge reachable by reading candidates in *some* order.

    Monotone fixed point: if every prerequisite of a candidate is known, its
    learned points may be added.  Adding knowledge never invalidates a step, so
    this computes exactly the reachable set and is a sound unsatisfiability
    check.
    """
    reached = set(known)
    changed = True
    while changed:
        changed = False
        for candidate in candidates.values():
            if set(candidate.prereq_codes) <= reached and not candidate.learned_set <= reached:
                reached |= candidate.learned_set
                changed = True
    return reached


def build_recommendation(
    conn: sqlite3.Connection,
    student: str,
    target_lesson_no: int,
    known_codes: set[str],
    previously_read: dict[int, list[int]],
) -> RecommendationOut:
    """Compute a plan inside an already-open read snapshot."""
    target = _target_row(conn, target_lesson_no)
    target_points = _prereq_rows(conn, target["version_id"])
    target_codes = {code for code, _ in target_points}
    target_version_no = target["version_no"]
    target_point_models = [
        KnowledgePoint(code=code, label=label, version_no=target_version_no, lesson_no=target_lesson_no)
        for code, label in target_points
    ]

    candidates = load_candidates(conn)
    # The target itself cannot be a preparatory step: it must be read after its
    # prerequisites are met.
    candidates.pop(target_lesson_no, None)

    initially_known = set(known_codes)
    snapshot_data = snapshot(conn, student)

    if target_codes <= initially_known:
        return RecommendationOut(
            student=student,
            target_lesson_no=target_lesson_no,
            target_title=target["title"],
            target_version_no=target_version_no,
            status="already_ready",
            target_prerequisites=target_point_models,
            known_before=sorted(initially_known),
            plan=[],
            missing_prerequisites=[],
            snapshot=snapshot_data,
        )

    reachable_codes = _closure(candidates, initially_known)
    if not target_codes <= reachable_codes:
        return RecommendationOut(
            student=student,
            target_lesson_no=target_lesson_no,
            target_title=target["title"],
            target_version_no=target_version_no,
            status="unsolvable",
            target_prerequisites=target_point_models,
            known_before=sorted(initially_known),
            plan=[],
            missing_prerequisites=_explain_missing(
                target_points, candidates, reachable_codes
            ),
            snapshot=snapshot_data,
        )

    chain = _shortest_chain(candidates, initially_known, target_codes, previously_read)
    if chain is None:  # pragma: no cover - closure says it is reachable
        return RecommendationOut(
            student=student,
            target_lesson_no=target_lesson_no,
            target_title=target["title"],
            target_version_no=target_version_no,
            status="unsolvable",
            target_prerequisites=target_point_models,
            known_before=sorted(initially_known),
            plan=[],
            missing_prerequisites=_explain_missing(
                target_points, candidates, reachable_codes
            ),
            snapshot=snapshot_data,
        )

    plan: list[PlanStep] = []
    running = set(initially_known)
    for index, candidate in enumerate(chain, start=1):
        newly = [code for code in candidate.learned_codes if code not in running]
        running |= candidate.learned_set
        previously = sorted(previously_read.get(candidate.lesson_no, []))
        plan.append(
            PlanStep(
                step=index,
                lesson_no=candidate.lesson_no,
                version_no=candidate.version_no,
                title=candidate.title,
                prerequisites=_knowledge_points(
                    candidate.prereq_codes,
                    candidate.prereq_labels,
                    candidate.lesson_no,
                    candidate.version_no,
                ),
                teaches=_knowledge_points(
                    candidate.learned_codes,
                    candidate.learned_labels,
                    candidate.lesson_no,
                    candidate.version_no,
                ),
                newly_learned_codes=newly,
                previously_read_version_nos=previously,
                is_reread=candidate.lesson_no in previously_read,
                is_new_lesson=candidate.lesson_no not in previously_read,
            )
        )

    return RecommendationOut(
        student=student,
        target_lesson_no=target_lesson_no,
        target_title=target["title"],
        target_version_no=target_version_no,
        status="ok",
        target_prerequisites=target_point_models,
        known_before=sorted(initially_known),
        plan=plan,
        missing_prerequisites=[],
        snapshot=snapshot_data,
    )


def _shortest_chain(
    candidates: dict[int, Candidate],
    initially_known: set[str],
    target_codes: set[str],
    previously_read: dict[int, list[int]],
) -> list[Candidate] | None:
    """BFS over known-set states; returns candidates in reading order."""
    start = frozenset(initially_known)
    parents: dict[frozenset[str], tuple[frozenset[str], int] | None] = {start: None}
    queue: deque[frozenset[str]] = deque([start])
    goal: frozenset[str] | None = None
    expansions = 0

    while queue and goal is None:
        state = queue.popleft()
        expansions += 1
        if expansions > MAX_SEARCH_STATES:
            raise ConflictError(
                "候选状态过多，无法在限定时间内证明最短补读顺序；请拆分知识点编号"
            )
        options = [
            candidate
            for candidate in candidates.values()
            if set(candidate.prereq_codes) <= state
            and not candidate.learned_set <= state
        ]
        options.sort(
            key=lambda c: (
                1 if c.lesson_no in previously_read else 0,
                c.lesson_no,
                c.version_no,
            )
        )
        for candidate in options:
            next_state = state | candidate.learned_set
            if next_state in parents:
                continue
            parents[next_state] = (state, candidate.lesson_no)
            if target_codes <= next_state:
                goal = next_state
                break
            queue.append(next_state)

    if goal is None:
        return None

    chain: list[Candidate] = []
    state = goal
    while parents[state] is not None:
        previous_state, lesson_no = parents[state]
        chain.append(candidates[lesson_no])
        state = previous_state
    chain.reverse()
    return chain


def _explain_missing(
    target_points: list[tuple[str, str]],
    candidates: dict[int, Candidate],
    reachable_codes: set[str],
) -> list[MissingPrerequisite]:
    """Target prerequisites that are *not* reachable, with the root cause.

    Codes a current lesson can still teach (possibly after other make-up
    reading) are excluded: they are missing now, but they are not a gap in the
    plan.  ``blocked_by`` names the root-cause codes — codes that some lesson
    needs but no current lesson teaches at all.
    """
    labels = dict(target_points)
    teachers: dict[str, list[Candidate]] = {}
    for candidate in candidates.values():
        for code in candidate.learned_codes:
            teachers.setdefault(code, []).append(candidate)

    def blockers_for(code: str, visiting: tuple[str, ...]) -> set[str]:
        if code in reachable_codes:
            return set()
        if code in visiting:
            # A prerequisite cycle with no entry point: every member is a root
            # cause, because no member can ever be reached first.
            return set(visiting[visiting.index(code):]) | {code}
        teacher_list = teachers.get(code)
        if not teacher_list:
            return {code}
        best: set[str] | None = None
        for teacher in teacher_list:
            caused: set[str] = set()
            for prereq in teacher.prereq_codes:
                if prereq in reachable_codes:
                    continue
                caused |= blockers_for(prereq, visiting + (code,))
            if best is None or len(caused) < len(best):
                best = caused
        return best or set()

    missing_codes = [
        code for code, _ in target_points if code not in reachable_codes
    ]
    result: list[MissingPrerequisite] = []
    for code in missing_codes:
        teacher_list = teachers.get(code, [])
        if teacher_list:
            blockers = sorted(blockers_for(code, ()))
            reason = "blocked_by_unmet_prerequisites"
        else:
            # The code itself is the root cause; there is no other code to blame.
            blockers = []
            reason = "never_taught_by_current_lessons"
        result.append(
            MissingPrerequisite(
                code=code,
                label=labels[code],
                reason=reason,
                taught_by=[f"{c.lesson_no}/{c.version_no}" for c in teacher_list],
                blocked_by=blockers,
            )
        )
    return result
