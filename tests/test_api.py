import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from dreamscape import api  # noqa: E402
from dreamscape.offline import OfflineLLM  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api.ProviderChain, "from_settings", classmethod(lambda cls, settings: OfflineLLM()))
    monkeypatch.setattr(api, "settings", api.Settings(output_dir=tmp_path))
    return TestClient(api.app)


def wait_for(client, story_id, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = client.get(f"/api/story/{story_id}").json()
        if status["stage"] != "running":
            return status
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_story_job_reports_progress_and_shows_in_gallery(client):
    response = client.post("/api/story", json={"prompt": "a quiet robot", "rounds": 2, "render_video": False})
    assert response.status_code == 202
    story_id = response.json()["story_id"]

    status = wait_for(client, story_id)
    assert status["stage"] == "done"
    assert status["story"]
    phases = [(e["phase"], e["status"]) for e in status["events"]]
    assert ("story", "complete") in phases and ("scenes", "complete") in phases
    assert phases[-1] == ("done", "complete")

    stories = client.get("/api/gallery").json()["stories"]
    assert [s["story_id"] for s in stories] == [story_id]
    assert stories[0]["scenes"] > 0 and not stories[0]["has_video"]


def test_rejects_bad_requests(client):
    assert client.post("/api/story", json={"prompt": "x", "rounds": 2}).status_code == 422
    assert client.post("/api/story", json={"prompt": "valid prompt", "rounds": 99}).status_code == 422
    assert client.get("/api/story/nope").status_code == 404
    assert client.get("/api/story/..%2F..%2Fetc").status_code == 404
