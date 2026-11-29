"""API surface: OpenAPI docs and error envelope."""

from __future__ import annotations

from conftest import kp, new_lesson, publish


def test_docs_and_openapi_available(client):
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    assert schema["info"]["title"]
    for path in (
        "/lessons",
        "/lessons/{lesson_no}/content",
        "/lessons/{lesson_no}/versions",
        "/lessons/{lesson_no}/versions/{version_no}",
        "/students/{student}/progress",
        "/students/{student}/knowledge",
        "/recommendations",
    ):
        assert path in schema["paths"], path


def test_error_envelope_is_stable(client):
    response = client.get("/lessons/42/content")
    assert response.status_code == 404
    assert set(response.json()["error"]) == {"code", "message"}
    assert response.json()["error"]["code"] == "not_found"


def test_health(client):
    body = client.get("/health").json()
    assert body["status"] == "ok"


def test_published_lesson_visible_in_catalog(client):
    new_lesson(client, 1, "陶土")
    publish(client, 1, body="v1", learned=[kp("soil")])
    lesson = client.get("/lessons").json()[0]
    assert lesson["current_version"] == 1
    assert lesson["version_count"] == 1
    assert lesson["learned_codes"] == ["soil"]
