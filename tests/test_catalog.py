"""Catalog: 16-lesson limit, versioning, current body, historical bodies."""

from __future__ import annotations

from conftest import kp, new_lesson, publish


def test_creates_at_most_sixteen_lessons(client):
    for lesson_no in range(1, 17):
        response = new_lesson(client, lesson_no, f"课 {lesson_no}")
        assert response.status_code == 201, response.text

    overflow = new_lesson(client, None, "第 17 节")
    assert overflow.status_code == 409
    assert overflow.json()["error"]["code"] == "conflict"

    assert len(client.get("/lessons").json()) == 16


def test_auto_assigns_lowest_free_lesson_number(client):
    assert new_lesson(client, None, "A").json()["lesson_no"] == 1
    assert new_lesson(client, 3, "B").json()["lesson_no"] == 3
    assert new_lesson(client, None, "C").json()["lesson_no"] == 2


def test_publishes_versions_and_serves_current_body(client):
    new_lesson(client, 1, "陶土")
    first = publish(client, 1, body="v1 正文", learned=[kp("soil")])
    assert first.status_code == 201
    assert first.json()["version_no"] == 1

    second = publish(client, 1, body="v2 正文", learned=[kp("soil"), kp("wedging")])
    assert second.json()["version_no"] == 2

    content = client.get("/lessons/1/content").json()
    assert content["version_no"] == 2
    assert content["body"] == "v2 正文"
    assert content["is_current"] is True

    historical = client.get("/lessons/1/versions/1").json()
    assert historical["body"] == "v1 正文"
    assert historical["is_current"] is False
    assert 1 in [v["version_no"] for v in client.get("/lessons/1/versions").json()["versions"]]


def test_knowledge_points_carry_the_declaring_version(client):
    new_lesson(client, 1, "陶土")
    publish(
        client,
        1,
        body="v1",
        prereqs=[kp("none.required")],
        learned=[kp("soil")],
    )
    publish(client, 1, body="v2", prereqs=[], learned=[kp("soil"), kp("wedging")])

    v1 = client.get("/lessons/1/versions/1").json()
    assert [p["code"] for p in v1["learned"]] == ["soil"]
    assert v1["learned"][0]["version_no"] == 1

    v2 = client.get("/lessons/1/versions/2").json()
    assert {p["code"]: p["version_no"] for p in v2["learned"]} == {
        "soil": 2,
        "wedging": 2,
    }


def test_optimistic_lock_rejects_stale_edit(client):
    new_lesson(client, 1, "陶土")
    publish(client, 1, body="v1", learned=[kp("soil")])
    stale = publish(client, 1, body="v2", learned=[kp("soil")], expect=0)
    assert stale.status_code == 409
    fresh = publish(client, 1, body="v2", learned=[kp("soil")], expect=1)
    assert fresh.status_code == 201


def test_version_payload_validation(client):
    new_lesson(client, 1, "陶土")
    duplicate = publish(client, 1, body="x", learned=[kp("a"), kp("a")])
    assert duplicate.status_code == 422
    overlap = publish(client, 1, body="x", prereqs=[kp("a")], learned=[kp("a")])
    assert overlap.status_code == 422
    empty_learned = client.post(
        "/lessons/1/versions", json={"body": "x", "learned": []}
    )
    assert empty_learned.status_code == 422


def test_unknown_lesson_and_version_are_404(client):
    assert client.get("/lessons/9/content").status_code == 404
    new_lesson(client, 1, "陶土")
    assert client.get("/lessons/1/content").status_code == 409  # exists, no draft yet
    assert client.get("/lessons/1/versions/4").status_code == 404
