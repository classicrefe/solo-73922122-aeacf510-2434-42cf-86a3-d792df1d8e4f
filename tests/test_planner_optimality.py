"""Cross-check the BFS planner against brute force on random catalogs.

The brute-force enumerator tries every reading order of a small candidate set,
so it provides an independent check that the BFS plan really is
minimum-length and prerequisite-ordered.
"""

from __future__ import annotations

import itertools
import random

import pytest
from conftest import kp, new_lesson, publish, recommend, report


def _brute_force_shortest(lessons, known, target_codes):
    """lessons: dict lesson_no -> (prereq_codes, learned_codes)."""
    numbers = list(lessons)
    for length in range(len(numbers) + 1):
        for order in itertools.permutations(numbers, length):
            state = set(known)
            ok = True
            for lesson_no in order:
                prereqs, learned = lessons[lesson_no]
                if not set(prereqs) <= state:
                    ok = False
                    break
                state |= set(learned)
            if ok and set(target_codes) <= state:
                return length
    return None


@pytest.mark.parametrize("seed", range(12))
def test_bfs_matches_bruteforce_on_random_catalogs(client, seed):
    rng = random.Random(seed)
    codes = [f"k{i}" for i in range(6)]
    lessons = {}
    for lesson_no in range(1, 7):
        learned = set(rng.sample(codes, rng.randint(1, 2)))
        prereqs = set(rng.sample(codes, rng.randint(0, 1))) - learned
        lessons[lesson_no] = (prereqs, learned)

    target_no = 7
    target_prereqs = set(rng.sample(codes, rng.randint(1, 2)))

    # Optional prior knowledge comes from a lesson the student actually read.
    known = set(rng.sample(codes, rng.randint(0, 1)))
    if known:
        new_lesson(client, 8, "先修")
        publish(client, 8, body="prior", learned=[kp(c) for c in sorted(known)])
        assert report(client, "ann", 8, 1).status_code == 201

    for lesson_no, (prereqs, learned) in lessons.items():
        new_lesson(client, lesson_no, f"L{lesson_no}")
        publish(
            client,
            lesson_no,
            body="body",
            prereqs=[kp(c) for c in sorted(prereqs)],
            learned=[kp(c) for c in sorted(learned)],
        )
    new_lesson(client, target_no, "目标")
    publish(
        client,
        target_no,
        body="target",
        prereqs=[kp(c) for c in sorted(target_prereqs)],
        learned=[kp("done")],
    )

    # The prep lesson must not accidentally also be a step: exclude it from the
    # candidate set the brute force is allowed to use, mirroring "already-read
    # knowledge is free".
    response = recommend(client, "ann", target_no).json()
    brute = _brute_force_shortest(lessons, known, target_prereqs)

    if response["status"] == "already_ready":
        assert target_prereqs <= known
        assert brute == 0
        return

    if response["status"] == "unsolvable":
        assert brute is None
        gap_codes = {item["code"] for item in response["missing_prerequisites"]}
        assert gap_codes
        return

    plan = response["plan"]
    state = set(known)
    for step in plan:
        assert {p["code"] for p in step["prerequisites"]} <= state
        state |= {p["code"] for p in step["teaches"]}
    assert target_prereqs <= state
    assert brute is not None
    assert len(plan) == brute
