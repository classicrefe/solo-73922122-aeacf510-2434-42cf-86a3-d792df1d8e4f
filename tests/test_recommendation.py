"""Recommendation: shortest make-up order, re-reads, unsolvable gaps, snapshots."""

from __future__ import annotations

from conftest import kp, new_lesson, publish, recommend, report


def test_uses_current_versions_and_orders_steps(client):
    new_lesson(client, 1, "基础")
    publish(client, 1, body="v1", learned=[kp("a")])
    new_lesson(client, 2, "进阶")
    publish(client, 2, body="v1", prereqs=[kp("a")], learned=[kp("b")])
    new_lesson(client, 3, "目标")
    publish(client, 3, body="v1", prereqs=[kp("b")], learned=[kp("c")])

    response = recommend(client, "ann", 3)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert [(s["lesson_no"], s["version_no"]) for s in body["plan"]] == [
        (1, 1),
        (2, 1),
    ]
    assert body["plan"][1]["newly_learned_codes"] == ["b"]


def test_picks_the_shortest_of_two_routes(client):
    # Route A: 1 -> 2 -> 4 (three steps).  Route B: 3 -> 4 (two steps).
    new_lesson(client, 1, "A1")
    publish(client, 1, body="v1", learned=[kp("a")])
    new_lesson(client, 2, "A2")
    publish(client, 2, body="v1", prereqs=[kp("a")], learned=[kp("b")])
    new_lesson(client, 3, "B1")
    publish(client, 3, body="v1", learned=[kp("b")])
    new_lesson(client, 4, "目标")
    publish(client, 4, body="v1", prereqs=[kp("b")], learned=[kp("d")])

    plan = recommend(client, "ann", 4).json()["plan"]
    assert [s["lesson_no"] for s in plan] == [3]


def test_already_ready_target_has_empty_plan(client):
    new_lesson(client, 1, "基础")
    publish(client, 1, body="v1", learned=[kp("a")])
    new_lesson(client, 2, "目标")
    publish(client, 2, body="v1", prereqs=[kp("a")], learned=[kp("b")])
    report(client, "ann", 1, 1)

    body = recommend(client, "ann", 2).json()
    assert body["status"] == "already_ready"
    assert body["plan"] == []


def test_rereads_old_lesson_when_new_version_adds_needed_point(client):
    new_lesson(client, 1, "拉坯")
    publish(client, 1, body="v1", learned=[kp("pull")])
    new_lesson(client, 2, "修坯")
    publish(client, 2, body="v1", prereqs=[kp("wall")], learned=[kp("trim")])
    report(client, "ann", 1, 1)

    # Until v2 ships, the target is unreachable.
    assert recommend(client, "ann", 2).json()["status"] == "unsolvable"

    publish(client, 1, body="v2", learned=[kp("pull"), kp("wall")])
    plan = recommend(client, "ann", 2).json()["plan"]
    assert len(plan) == 1
    step = plan[0]
    assert (step["lesson_no"], step["version_no"]) == (1, 2)
    assert step["is_reread"] is True
    assert step["is_new_lesson"] is False
    assert step["previously_read_version_nos"] == [1]
    assert step["newly_learned_codes"] == ["wall"]


def test_unsolvable_lists_missing_points_with_root_cause(client):
    new_lesson(client, 1, "施釉")
    publish(client, 1, body="v1", prereqs=[kp("safety")], learned=[kp("glaze")])
    new_lesson(client, 2, "目标")
    publish(client, 2, body="v1", prereqs=[kp("glaze"), kp("unobtainable")], learned=[kp("x")])

    body = recommend(client, "ann", 2).json()
    assert body["status"] == "unsolvable"
    assert body["plan"] == []
    missing = {m["code"]: m for m in body["missing_prerequisites"]}
    assert set(missing) == {"glaze", "unobtainable"}
    assert missing["glaze"]["reason"] == "blocked_by_unmet_prerequisites"
    assert missing["glaze"]["taught_by"] == ["1/1"]
    assert missing["glaze"]["blocked_by"] == ["safety"]
    assert missing["unobtainable"]["reason"] == "never_taught_by_current_lessons"


def test_target_lesson_is_not_used_as_its_own_prerequisite(client):
    # A cyclic catalog: the target needs b, and only the target teaches b.
    new_lesson(client, 1, "目标")
    publish(client, 1, body="v1", prereqs=[kp("b")], learned=[kp("a")])
    new_lesson(client, 2, "另一课")
    publish(client, 2, body="v1", prereqs=[kp("a")], learned=[kp("b")])

    body = recommend(client, "fresh", 1).json()
    assert body["status"] == "unsolvable"
    missing = {m["code"]: m for m in body["missing_prerequisites"]}
    assert set(missing) == {"b"}
    # b is taught by lesson 2, which needs a; a is taught only by the target,
    # which cannot prepare itself.
    assert missing["b"]["taught_by"] == ["2/1"]
    assert missing["b"]["blocked_by"] == ["a"]


def test_cycles_are_invalid_and_reported_as_unreachable(client):
    new_lesson(client, 1, "甲")
    publish(client, 1, body="v1", prereqs=[kp("y")], learned=[kp("x")])
    new_lesson(client, 2, "乙")
    publish(client, 2, body="v1", prereqs=[kp("x")], learned=[kp("y")])
    new_lesson(client, 3, "目标")
    publish(client, 3, body="v1", prereqs=[kp("x")], learned=[kp("z")])

    body = recommend(client, "fresh", 3).json()
    assert body["status"] == "unsolvable"
    gap = body["missing_prerequisites"][0]
    assert gap["code"] == "x"
    assert gap["taught_by"] == ["1/1"]
    # The cycle x <-> y has no entry point, so both members are root causes.
    assert gap["blocked_by"] == ["x", "y"]


def test_snapshot_is_identical_for_unchanged_state(client):
    new_lesson(client, 1, "目标")
    publish(client, 1, body="v1", prereqs=[], learned=[kp("a")])
    first = recommend(client, "ann", 1).json()["snapshot"]
    second = recommend(client, "ann", 1).json()["snapshot"]
    assert first["catalog_revision"] == second["catalog_revision"]
    assert first["progress_revision"] == second["progress_revision"]

    publish(client, 1, body="v2", prereqs=[], learned=[kp("a"), kp("b")])
    third = recommend(client, "ann", 1).json()["snapshot"]
    assert third["catalog_revision"] > first["catalog_revision"]


def test_recommendation_uses_one_committed_state(client):
    """A plan must never mix a version published mid-request with old progress.

    We can only assert the observable contract: every plan step is the current
    version at snapshot time, and the reported revisions are self-consistent.
    """
    new_lesson(client, 1, "基础")
    publish(client, 1, body="v1", learned=[kp("a")])
    new_lesson(client, 2, "目标")
    publish(client, 2, body="v1", prereqs=[kp("a")], learned=[kp("b")])
    report(client, "ann", 1, 1)

    body = recommend(client, "ann", 2).json()
    catalog = client.get("/lessons").json()
    current = {l["lesson_no"]: l["current_version"] for l in catalog}
    for step in body["plan"]:
        assert step["version_no"] == current[step["lesson_no"]]
    assert body["snapshot"]["progress_revision"] >= 1


def test_unknown_target_is_404_and_undrafted_target_is_409(client):
    assert recommend(client, "ann", 5).status_code == 404
    new_lesson(client, 1, "空课")
    assert recommend(client, "ann", 1).status_code == 409


def test_seeded_demo_produces_expected_plans(seeded_client):
    body = recommend(seeded_client, "xiaoming", 7).json()
    assert body["status"] == "ok"
    assert [(s["lesson_no"], s["version_no"]) for s in body["plan"]] == [
        (5, 3),
        (6, 1),
    ]
    assert body["plan"][0]["is_reread"] is True

    gap = recommend(seeded_client, "xiaoming", 8).json()
    assert gap["status"] == "unsolvable"
    assert [m["code"] for m in gap["missing_prerequisites"]] == ["glaze.safety"]
    assert gap["missing_prerequisites"][0]["reason"] == "never_taught_by_current_lessons"
