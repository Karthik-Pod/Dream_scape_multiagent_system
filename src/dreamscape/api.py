"""HTTP API for the web frontend. Run with: uvicorn dreamscape.api:app --reload

A story is generated in a background thread and identified by its run folder name.
Clients poll GET /api/story/{id} for progress events. Finished runs are read straight
from disk, so the gallery survives server restarts; only in-flight progress is in memory.
"""

from __future__ import annotations

import copy
import logging
import re
import threading

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .config import Settings
from .llm import ProviderChain
from .pipeline import Run, make_scenes, render, write_story

log = logging.getLogger(__name__)
settings = Settings.from_env()
app = FastAPI(title="DreamScape")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173"], allow_methods=["*"], allow_headers=["*"])

RUN_ID = re.compile(r"^[0-9a-f]{8}$")
_jobs: dict[str, dict] = {}
_lock = threading.Lock()


class StoryRequest(BaseModel):
    prompt: str = Field(min_length=3, max_length=500)
    rounds: int = Field(5, ge=1, le=12)
    render_video: bool = True


def _event(run_id: str, phase: str, status: str, detail: str = "") -> None:
    with _lock:
        job = _jobs[run_id]
        job["events"].append({"phase": phase, "status": status, "detail": detail})
        if status == "failed":
            job["stage"] = "failed"
        elif phase == "done":
            job["stage"] = "done"


def _job(run: Run, request: StoryRequest) -> None:
    def on_story_event(event: str, data: dict) -> None:
        if event == "round_end":
            note = " (revised for continuity)" if data.get("revised") else ""
            detail = f"round {data['round']}: kept the {data['winner']} agent's passage{note}"
            _event(run.id, "story", "running", detail)

    phase = "story"
    try:
        llm = ProviderChain.from_settings(settings)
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
