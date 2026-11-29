"""Pytest fixtures: fresh seeded database and API client per test."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("POTTERY_DB_PATH", str(db_path))
    monkeypatch.setenv("POTTERY_SEED", "0")
    # Background consolidation is exercised explicitly in test_compaction.py;
    # leaving it off keeps API tests deterministic.
    monkeypatch.setenv("POTTERY_COMPACT", "0")
    # Import after env is set so nothing cached points at another database.
    import importlib

    from app import db as db_module
    from app import main as main_module

    importlib.reload(db_module)
    importlib.reload(main_module)
    return str(db_path)


@pytest.fixture()
def client(app_env):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def seeded_client(client):
    response = client.post("/demo/seed")
    assert response.status_code == 200, response.text
    return client


def publish(client, lesson_no: int, *, body: str, prereqs=None, learned=None, note="", expect=None):
    payload = {
        "body": body,
        "note": note,
        "prerequisites": prereqs or [],
        "learned": learned or [],
    }
    if expect is not None:
        payload["expected_current_version"] = expect
    return client.post(f"/lessons/{lesson_no}/versions", json=payload)


def kp(code: str, label: str | None = None) -> dict:
    return {"code": code, "label": label or code}


def report(client, student: str, lesson_no: int, version_no: int):
    return client.post(
        f"/students/{student}/progress",
        json={"lesson_no": lesson_no, "version_no": version_no},
    )


def recommend(client, student: str, target: int):
    return client.post(
        "/recommendations", json={"student": student, "target_lesson_no": target}
    )


def new_lesson(client, lesson_no: int | None, title: str):
    payload = {"title": title}
    if lesson_no is not None:
        payload["lesson_no"] = lesson_no
    return client.post("/lessons", json=payload)
