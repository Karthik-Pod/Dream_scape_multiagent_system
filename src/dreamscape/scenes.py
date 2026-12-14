"""Turn finished prose into structured scenes that the media stages can render."""

from __future__ import annotations

import logging

from pydantic import BaseModel, Field, field_validator

from .agents import TONES
from .llm import LLM, complete_json
from .memory import StoryMemory

log = logging.getLogger(__name__)

NARRATION_STYLES = ("calm", "urgent", "whispered", "dramatic", "melancholic")
MIN_SCENES, MAX_SCENES = 2, 8


class DialogueLine(BaseModel):
    speaker: str
    line: str


class Scene(BaseModel):
    index: int
    title: str
    text: str
    location: str = "unspecified"
    time_of_day: str = "unknown"
    tone: str = "mysterious"
    tension: int = Field(5, ge=1, le=10)
    narration_style: str = "calm"
    dialogue: list[DialogueLine] = Field(default_factory=list)
    visual_prompt: str = ""

    @field_validator("tone", mode="before")
    @classmethod
    def _known_tone(cls, value: object) -> str:
        tone = str(value or "").lower().strip()
        return tone if tone in TONES else "mysterious"

    @field_validator("narration_style", mode="before")
    @classmethod
    def _known_style(cls, value: object) -> str:
        style = str(value or "").lower().strip()
        return style if style in NARRATION_STYLES else "calm"

    @field_validator("tension", mode="before")
    @classmethod
    def _clamp_tension(cls, value: object) -> int:
        try:
            return max(1, min(10, int(value)))
        except (TypeError, ValueError):
            return 5


SEGMENT_SYSTEM = f"""Split the story into {MIN_SCENES}-{MAX_SCENES} scenes. Start a new scene when the
location, time, or dramatic situation changes. Copy the text exactly; do not rewrite or summarise.
Return JSON: {{"scenes": [{{"title": str, "text": str}}]}}"""

STRUCTURE_SYSTEM = f"""You are preparing a story scene for illustration and narration.
Return JSON:
{{"location": str, "time_of_day": str, "tone": one of {list(TONES)},
  "tension": integer 1-10, "narration_style": one of {list(NARRATION_STYLES)},
  "dialogue": [{{"speaker": str, "line": str}}],
  "visual_prompt": "one image prompt, 40-80 words: subject, setting, lighting, composition, art style"}}
Only list dialogue that appears in the text, in order."""


def split_into_scenes(llm: LLM, story: str) -> list[tuple[str, str]]:
    """Return (title, text) pairs. Falls back to grouping paragraphs if the model's split is unusable."""
    try:
        data = complete_json(llm, SEGMENT_SYSTEM, story, tier="fast", temperature=0.2, max_tokens=4096)
        scenes = [
            (str(s.get("title") or f"Scene {i}"), str(s.get("text", "")).strip())
            for i, s in enumerate(data.get("scenes", []), start=1)
            if isinstance(s, dict)
        ]
        scenes = [(title, text) for title, text in scenes if text]
        if MIN_SCENES <= len(scenes) <= MAX_SCENES and _covers(story, scenes):
            return scenes
        log.warning("Scene split looked wrong (%d scenes); grouping paragraphs instead", len(scenes))
    except Exception as exc:  # noqa: BLE001
        log.warning("Scene split failed (%s); grouping paragraphs instead", exc)
    return paragraph_scenes(story)


def _covers(story: str, scenes: list[tuple[str, str]], min_ratio: float = 0.8) -> bool:
    """Guard against the model summarising instead of splitting."""
    kept = sum(len(text.split()) for _, text in scenes)
    return kept >= min_ratio * len(story.split())


def paragraph_scenes(story: str, target: int = 4) -> list[tuple[str, str]]:
    paragraphs = [p.strip() for p in story.split("\n\n") if p.strip()]
    if not paragraphs:
        return []
    size = max(1, -(-len(paragraphs) // target))  # ceiling division
    groups = [paragraphs[i : i + size] for i in range(0, len(paragraphs), size)]
    return [(f"Scene {i}", "\n\n".join(group)) for i, group in enumerate(groups, start=1)]


def structure_scene(llm: LLM, index: int, title: str, text: str, cast: str) -> Scene:
    user = f"Characters:\n{cast}\n\nScene text:\n{text}"
    try:
        data = complete_json(llm, STRUCTURE_SYSTEM, user, tier="fast", temperature=0.3, max_tokens=1200)
        return Scene(index=index, title=title, text=text, **_known_fields(data))
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not structure scene %d (%s); using defaults", index, exc)
        return Scene(index=index, title=title, text=text, visual_prompt=f"{title}. {text[:300]}")


def _known_fields(data: dict) -> dict:
    allowed = set(Scene.model_fields) - {"index", "title", "text"}
    fields = {k: v for k, v in data.items() if k in allowed}
    fields["dialogue"] = [
        d for d in fields.get("dialogue", []) if isinstance(d, dict) and d.get("speaker") and d.get("line")
    ]
    return fields


def build_scenes(llm: LLM, memory: StoryMemory) -> list[Scene]:
    cast = memory.cast_summary()
    return [
        structure_scene(llm, i, title, text, cast)
        for i, (title, text) in enumerate(split_into_scenes(llm, memory.text()), start=1)
    ]
