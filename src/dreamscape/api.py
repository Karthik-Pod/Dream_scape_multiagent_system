"""HTTP API for the web frontend. Run with: uvicorn dreamscape.api:app --reload

A story is generated in a background thread and identified by its run folder name.
Clients follow progress either by streaming GET /api/story/{id}/events (Server-Sent
Events, including each agent's intent as it is formed) or by polling GET /api/story/{id}.
Finished runs are read straight from disk, so the gallery survives server restarts;
only in-flight progress is in memory.

All jobs share one LLM client, so the provider rate limit (e.g. Groq's requests per
minute) is enforced across concurrent stories instead of per story.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import threading
from collections.abc import AsyncIterator

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from .config import Settings
from .llm import LLM, ProviderChain
from .pipeline import Run, make_scenes, render, write_story

log = logging.getLogger(__name__)
settings = Settings.from_env()
app = FastAPI(title="DreamScape")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173"], allow_methods=["*"], allow_headers=["*"])

RUN_ID = re.compile(r"^[0-9a-f]{8}$")
_jobs: dict[str, dict] = {}
_lock = threading.Lock()

# One client for the whole process: its per-provider RateLimiter is what keeps
# concurrent jobs under the provider's quota.
_llm: LLM | None = None
_llm_lock = threading.Lock()

STREAM_POLL_SECONDS = 0.25
STREAM_KEEPALIVE_SECONDS = 15.0


def get_llm() -> LLM:
    """Return the process-wide LLM client, building it on first use."""
    global _llm
    with _llm_lock:
        if _llm is None:
            _llm = ProviderChain.from_settings(settings)
        return _llm


def reset_llm() -> None:
    """Drop the shared client (after settings change, and between tests)."""
    global _llm
    with _llm_lock:
        _llm = None


class StoryRequest(BaseModel):
    prompt: str = Field(min_length=3, max_length=500)
    rounds: int = Field(5, ge=1, le=12)
    render_video: bool = True


def _event(run_id: str, phase: str, status: str, detail: str = "", **extra) -> None:
    """Append a progress event. `id` is its index, used by SSE clients to resume."""
    with _lock:
        job = _jobs[run_id]
        event = {"id": len(job["events"]), "phase": phase, "status": status, "detail": detail}
        event.update(extra)
        job["events"].append(event)
        if status == "failed":
            job["stage"] = "failed"
        elif phase == "done":
            job["stage"] = "done"


def _job(run: Run, request: StoryRequest) -> None:
    def on_story_event(event: str, data: dict) -> None:
        if event == "round_start":
            _event(
                run.id,
                "story",
                "running",
                f"round {data['round']} ({data['arc_stage']})",
                kind="round_start",
                round=data["round"],
            )
        elif event == "intent":
            _event(
                run.id,
                "story",
                "running",
                f"{data['agent']}: {data['intent']}",
                kind="intent",
                agent=data["agent"],
                intent=data["intent"],
            )
        elif event == "round_end":
            _event(
                run.id,
                "story",
                "running",
                f"round {data['round']}: kept the {data['winner']} agent's passage",
                kind="round_end",
                round=data["round"],
                winner=data["winner"],
            )

    phase = "story"
    try:
        llm = get_llm()
        _event(run.id, phase, "running", f"{request.rounds} rounds")
        write_story(llm, request.prompt, request.rounds, settings.output_dir, on_event=on_story_event, run=run)
        _event(run.id, phase, "complete")

        phase = "scenes"
        _event(run.id, phase, "running")
        scenes = make_scenes(llm, run)
        _event(run.id, phase, "complete", f"{len(scenes)} scenes")

        if request.render_video:
            phase = "render"
            _event(run.id, phase, "running", "images, narration and video")
            render(run, settings.models_dir, image_backend=settings.image_backend)
            _event(run.id, phase, "complete")
        _event(run.id, "done", "complete")
    except Exception as exc:  # noqa: BLE001 - every failure is reported to the client
        log.exception("Run %s failed", run.id)
        _event(run.id, phase, "failed", str(exc)[:300])


def _run_or_404(run_id: str) -> Run:
    if not RUN_ID.match(run_id):
        raise HTTPException(404, "unknown story")
    run = Run(settings.output_dir / run_id)
    if not run.path.is_dir():
        raise HTTPException(404, "unknown story")
    return run


@app.post("/api/story", status_code=202)
def create_story(request: StoryRequest) -> dict:
    settings.output_dir.mkdir(parents=True, exist_ok=True)
    run = Run.create(settings.output_dir)
    with _lock:
        _jobs[run.id] = {"stage": "running", "events": []}
    threading.Thread(target=_job, args=(run, request), daemon=True).start()
    return {"story_id": run.id}


@app.get("/api/story/{run_id}")
def get_story(run_id: str) -> dict:
    run = _run_or_404(run_id)
    with _lock:
        job = copy.deepcopy(_jobs.get(run_id) or {"stage": "done", "events": []})
    if run.story_file.exists():
        job["story"] = run.load_story().text()
    job["has_video"] = run.video_file.exists()
    return job


def _sse(event: dict | None, name: str = "progress") -> str:
    """Format one Server-Sent Events frame."""
    if event is None:
        return f"event: {name}\ndata: {{}}\n\n"
    return f"id: {event['id']}\nevent: {name}\ndata: {json.dumps(event)}\n\n"


async def _event_stream(run_id: str, start: int) -> AsyncIterator[str]:
    """Yield events from index `start` until the job stops running, then an `end` frame.

    Events live in an in-memory list, so the stream polls it cheaply instead of
    holding a thread per client. Runs not in memory (finished before a restart) end at once.
    """
    sent = start
    idle = 0.0
    while True:
        with _lock:
            job = _jobs.get(run_id)
            pending = copy.deepcopy(job["events"][sent:]) if job else []
            running = bool(job) and job["stage"] == "running"
        for event in pending:
            yield _sse(event)
        sent += len(pending)
        if not running:
            yield _sse(None, "end")
            return
        if pending:
            idle = 0.0
        elif idle >= STREAM_KEEPALIVE_SECONDS:
            yield ": keepalive\n\n"  # comment frame keeps proxies from closing an idle stream
            idle = 0.0
        await asyncio.sleep(STREAM_POLL_SECONDS)
        idle += STREAM_POLL_SECONDS


@app.get("/api/story/{run_id}/events")
def stream_events(run_id: str, last_event_id: str | None = Header(None)) -> StreamingResponse:
    """Stream progress as Server-Sent Events. Reconnects resume after `Last-Event-ID`."""
    _run_or_404(run_id)
    start = int(last_event_id) + 1 if last_event_id and last_event_id.isdigit() else 0
    return StreamingResponse(
        _event_stream(run_id, start),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/story/{run_id}/video")
def get_video(run_id: str) -> FileResponse:
    run = _run_or_404(run_id)
    if not run.video_file.exists():
        raise HTTPException(404, "no video for this story")
    return FileResponse(run.video_file, media_type="video/mp4", filename=f"dreamscape_{run_id}.mp4")


@app.get("/api/gallery")
def gallery() -> dict:
    root = settings.output_dir
    story_files = sorted(root.glob("*/story.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    stories = []
    for story_file in story_files:
        run = Run(story_file.parent)
        memory = run.load_story()
        stories.append(
            {
                "story_id": run.id,
                "prompt": memory.prompt,
                "story": memory.text()[:400],
                "scenes": len(run.load_scenes()) if run.scenes_file.exists() else 0,
                "has_video": run.video_file.exists(),
            }
        )
    return {"stories": stories}
