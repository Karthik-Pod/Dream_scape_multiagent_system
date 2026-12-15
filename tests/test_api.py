import json
import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from dreamscape import api  # noqa: E402
from dreamscape.offline import OfflineLLM  # noqa: E402


@pytest.fixture
def builds():
    """Counts how many LLM clients the API builds."""
    return []


@pytest.fixture
def client(tmp_path, monkeypatch, builds):
    def build(cls, settings):
        builds.append(settings)
        return OfflineLLM()

    monkeypatch.setattr(api.ProviderChain, "from_settings", classmethod(build))
    monkeypatch.setattr(api, "settings", api.Settings(output_dir=tmp_path))
    monkeypatch.setattr(api, "STREAM_POLL_SECONDS", 0.01)
    api.reset_llm()
    yield TestClient(api.app)
    api.reset_llm()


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


def _parse_sse(body):
    """Return (event name, data dict, id) for each frame of an SSE body."""
    frames = []
    for block in body.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        frames.append((fields.get("event"), json.loads(fields.get("data", "{}")), fields.get("id")))
    return frames


def test_concurrent_jobs_share_one_llm_client(client, builds):
    ids = [
        client.post("/api/story", json={"prompt": f"story {i}", "rounds": 1, "render_video": False}).json()["story_id"]
        for i in range(3)
    ]
    for story_id in ids:
        assert wait_for(client, story_id)["stage"] == "done"
    assert len(builds) == 1


def test_event_stream_delivers_intents_live_and_ends(client):
    story_id = client.post("/api/story", json={"prompt": "a quiet robot", "rounds": 2, "render_video": False}).json()[
        "story_id"
    ]
    with client.stream("GET", f"/api/story/{story_id}/events") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        body = "".join(response.iter_text())

    frames = _parse_sse(body)
    assert frames[-1][0] == "end"
    events = [data for name, data, _ in frames if name == "progress"]
    assert [e["id"] for e in events] == list(range(len(events)))  # complete, in order, no gaps

    intents = [e for e in events if e.get("kind") == "intent"]
    assert intents and all(e["agent"] and e["intent"] for e in intents)
    assert {e["round"] for e in events if e.get("kind") == "round_end"} == {1, 2}
    assert (events[-1]["phase"], events[-1]["status"]) == ("done", "complete")

    # The polling endpoint sees the same events.
    assert client.get(f"/api/story/{story_id}").json()["events"] == events


def test_event_stream_resumes_after_last_event_id(client):
    story_id = client.post("/api/story", json={"prompt": "a quiet robot", "rounds": 1, "render_video": False}).json()[
        "story_id"
    ]
    total = len(wait_for(client, story_id)["events"])
    response = client.get(f"/api/story/{story_id}/events", headers={"Last-Event-ID": "2"})
    ids = [int(i) for name, _, i in _parse_sse(response.text) if name == "progress"]
    assert ids == list(range(3, total))


def test_event_stream_for_unknown_story_is_404(client):
    assert client.get("/api/story/deadbeef/events").status_code == 404
