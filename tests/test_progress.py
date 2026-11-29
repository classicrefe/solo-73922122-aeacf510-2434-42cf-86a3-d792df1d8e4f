"""Progress: late reports credit only the old draft's learned points."""

from __future__ import annotations

from conftest import kp, new_lesson, publish, report


def test_late_report_credits_only_old_draft_points(client):
    new_lesson(client, 1, "拉坯")
    publish(client, 1, body="v1", learned=[kp("wheel.pull")])
    publish(
        client,
        1,
        body="v2",
        learned=[kp("wheel.pull"), kp("wheel.wall")],
    )

    late = report(client, "ann", 1, 1)
    assert late.status_code == 201
    body = late.json()
    assert body["is_late"] is True
    assert body["current_version_no"] == 2
    assert [p["code"] for p in body["learned_from_version"]] == ["wheel.pull"]
    assert [p["code"] for p in body["newly_learned"]] == ["wheel.pull"]

    knowledge = client.get("/students/ann/knowledge").json()
    assert knowledge["known_codes"] == ["wheel.pull"]


def test_current_report_credits_all_points(client):
    new_lesson(client, 1, "拉坯")
    publish(client, 1, body="v1", learned=[kp("wheel.pull")])
    report(client, "ann", 1, 1).json()
    publish(client, 1, body="v2", learned=[kp("wheel.pull"), kp("wheel.wall")])

    current = report(client, "ann", 1, 2)
    assert current.status_code == 201
    assert current.json()["is_late"] is False
    assert [p["code"] for p in current.json()["newly_learned"]] == ["wheel.wall"]

    knowledge = client.get("/students/ann/knowledge").json()
    assert set(knowledge["known_codes"]) == {"wheel.pull", "wheel.wall"}
    # The first report of each point is cited.
    citations = {k["code"]: k["learned_from"]["version_no"] for k in knowledge["known"]}
    assert citations == {"wheel.pull": 1, "wheel.wall": 2}


def test_is_late_is_stamped_at_report_time(client):
    new_lesson(client, 1, "拉坯")
    publish(client, 1, body="v1", learned=[kp("a")])
    timely = report(client, "ann", 1, 1).json()
    assert timely["is_late"] is False

    publish(client, 1, body="v2", learned=[kp("a"), kp("b")])
    # Publishing later must not reclassify the earlier timely report.
    history = client.get("/students/ann/progress").json()
    assert history["progress"][0]["is_late"] is False


def test_duplicate_report_is_idempotent(client):
    new_lesson(client, 1, "拉坯")
    publish(client, 1, body="v1", learned=[kp("a")])
    first = report(client, "ann", 1, 1)
    assert first.status_code == 201
    second = report(client, "ann", 1, 1)
    assert second.status_code == 200
    assert second.json()["already_reported"] is True
    assert second.json()["newly_learned"] == []
    assert second.json()["reported_at"] == first.json()["reported_at"]
    assert len(client.get("/students/ann/progress").json()["progress"]) == 1


def test_reports_are_isolated_per_student(client):
    new_lesson(client, 1, "拉坯")
    publish(client, 1, body="v1", learned=[kp("a")])
    report(client, "ann", 1, 1)
    assert client.get("/students/bob/knowledge").json()["known_codes"] == []


def test_reporting_unknown_version_is_rejected(client):
    new_lesson(client, 1, "拉坯")
    publish(client, 1, body="v1", learned=[kp("a")])
    assert report(client, "ann", 1, 7).status_code == 404
    assert report(client, "ann", 9, 1).status_code == 404
