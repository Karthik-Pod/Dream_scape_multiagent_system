"""End-to-end runs, each stored in its own folder so stages can be resumed or re-rendered."""

from __future__ import annotations

import json
import logging
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from .engine import EventHandler, RoundResult, StoryEngine
from .llm import LLM
from .memory import StoryMemory
from .scenes import Scene, build_scenes

log = logging.getLogger(__name__)


@dataclass
class Run:
    """A folder holding one story and everything generated from it."""

    path: Path

    @classmethod
    def create(cls, root: Path) -> Run:
        path = root / uuid.uuid4().hex[:8]
        path.mkdir(parents=True)
        return cls(path)

    @property
    def id(self) -> str:
        return self.path.name

    @property
    def story_file(self) -> Path:
        return self.path / "story.json"

    @property
    def rounds_file(self) -> Path:
        return self.path / "rounds.json"

    @property
    def scenes_file(self) -> Path:
        return self.path / "scenes.json"

    @property
    def video_file(self) -> Path:
        return self.path / "story.mp4"

    def save_story(self, memory: StoryMemory) -> None:
        self.story_file.write_text(json.dumps(memory.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        (self.path / "story.md").write_text(f"# {memory.prompt}\n\n{memory.text()}\n", encoding="utf-8")

    def save_rounds(self, results: list[RoundResult]) -> None:
        """Keep every round's intents, proposals and verdict, not just the winning passage.

        This is the raw material for judge-bias and agent-win-rate analysis.
        """
        payload = [r.to_dict() for r in results]
        self.rounds_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    def load_rounds(self) -> list[dict]:
        return json.loads(self.rounds_file.read_text(encoding="utf-8"))

    def load_story(self) -> StoryMemory:
        return StoryMemory.from_dict(json.loads(self.story_file.read_text(encoding="utf-8")))

    def save_scenes(self, scenes: list[Scene]) -> None:
        self.scenes_file.write_text(
            json.dumps([s.model_dump() for s in scenes], indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def load_scenes(self) -> list[Scene]:
        return [Scene.model_validate(s) for s in json.loads(self.scenes_file.read_text(encoding="utf-8"))]


def write_story(
    llm: LLM,
    prompt: str,
    rounds: int,
    root: Path,
    on_event: EventHandler | None = None,
    run: Run | None = None,
) -> Run:
    created_here = run is None
    run = run or Run.create(root)
    try:
        memory, results = StoryEngine(llm, on_event=on_event).write(prompt, rounds)
    except BaseException:
        if created_here:
            shutil.rmtree(run.path, ignore_errors=True)  # don't leave empty run folders behind
        raise
    run.save_story(memory)
    run.save_rounds(results)
    return run


def make_scenes(llm: LLM, run: Run) -> list[Scene]:
    scenes = build_scenes(llm, run.load_story())
    run.save_scenes(scenes)
    return scenes


def render(
    run: Run,
    models_dir: Path,
    *,
    narrate: bool = True,
    image_backend: str = "auto",
) -> Path:
    """Images, narration and video for an already-structured run."""
    try:
        from .media.images import make_backend, render_image
        from .media.video import assemble
    except ImportError as exc:
        raise RuntimeError('Media extras missing. Install with: pip install -e ".[media]"') from exc

    scenes = run.load_scenes()
    images_dir, audio_dir = run.path / "images", run.path / "audio"
    images_dir.mkdir(exist_ok=True)
    audio_dir.mkdir(exist_ok=True)

    backend = make_backend(image_backend)
    images = [render_image(scene, images_dir, run.id, backend) for scene in scenes]

    audio: list[Path | None] = [None] * len(scenes)
    if narrate:
        from .media.narration import Narrator

        narrator = Narrator(models_dir)
        audio = [narrator.narrate(scene, audio_dir) for scene in scenes]

    return assemble(images, audio, run.video_file)
