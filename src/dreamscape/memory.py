"""Shared story memory: the text so far, the cast, and the rules of the world."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field

from .llm import LLM, complete_json

log = logging.getLogger(__name__)

ARC_STAGES = ("exposition", "rising_action", "climax", "falling_action", "resolution")


def arc_stage(round_index: int, total_rounds: int) -> str:
    """Map a 0-based round index onto the five-act arc.

    The first round is always exposition and the last always resolution, so short
    stories still reach a climax instead of skipping it.
    """
    if total_rounds <= 1:
        return ARC_STAGES[0]
    last = len(ARC_STAGES) - 1
    progress = min(round_index, total_rounds - 1) / (total_rounds - 1)
    return ARC_STAGES[round(progress * last)]


@dataclass
class Segment:
    round: int
    agent: str
    arc_stage: str
    tone: str
    text: str


@dataclass
class Character:
    name: str
    role: str = ""
    traits: list[str] = field(default_factory=list)
    goal: str = ""
    notes: list[str] = field(default_factory=list)


@dataclass
class StoryMemory:
    prompt: str
    segments: list[Segment] = field(default_factory=list)
    characters: dict[str, Character] = field(default_factory=dict)
    world_rules: list[str] = field(default_factory=list)

    @property
    def rounds_done(self) -> int:
        return len(self.segments)

    def text(self) -> str:
        return "\n\n".join(s.text for s in self.segments)

    def recent_text(self, max_chars: int = 2500) -> str:
        """Tail of the story, cut at a paragraph boundary where possible."""
        full = self.text()
        if len(full) <= max_chars:
            return full
        tail = full[-max_chars:]
        cut = tail.find("\n\n")
        return tail[cut + 2 :] if 0 <= cut < max_chars // 2 else tail

    def add_segment(self, segment: Segment) -> None:
        self.segments.append(segment)

    def note_character(self, name: str, note: str) -> None:
        character = self.characters.setdefault(name, Character(name=name))
        character.notes.append(note)
        del character.notes[:-5]  # keep only the latest few notes per character

    def cast_summary(self) -> str:
        if not self.characters:
            return "No established characters yet."
        lines = []
        for c in self.characters.values():
            parts = [c.role, ", ".join(c.traits), f"wants: {c.goal}" if c.goal else ""]
            line = f"- {c.name}: " + "; ".join(p for p in parts if p)
            if c.notes:
                line += f" (latest: {c.notes[-1]})"
            lines.append(line)
        return "\n".join(lines)

    def world_summary(self) -> str:
        if not self.world_rules:
            return "No fixed world rules yet."
        return "\n".join(f"- {rule}" for rule in self.world_rules)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> StoryMemory:
        return cls(
            prompt=data["prompt"],
            segments=[Segment(**s) for s in data.get("segments", [])],
            characters={k: Character(**v) for k, v in data.get("characters", {}).items()},
            world_rules=list(data.get("world_rules", [])),
        )


BOOTSTRAP_SYSTEM = """You set up the starting cast and world for a collaborative story.
Return JSON:
{"characters": [{"name": str, "role": str, "traits": [str], "goal": str}],
 "world_rules": [str]}
Use 1-4 characters and 0-5 world rules. Only include what the premise implies."""


def bootstrap_memory(llm: LLM, prompt: str) -> StoryMemory:
    """Seed memory with characters and world rules implied by the premise."""
    memory = StoryMemory(prompt=prompt)
    try:
        data = complete_json(llm, BOOTSTRAP_SYSTEM, f"Premise: {prompt}", tier="smart", temperature=0.4)
    except Exception as exc:  # noqa: BLE001 - a story can start without a seeded cast
        log.warning("Could not bootstrap story memory: %s", exc)
        return memory

    for raw in data.get("characters", [])[:4]:
        if isinstance(raw, dict) and raw.get("name"):
            memory.characters[raw["name"]] = Character(
                name=str(raw["name"]),
                role=str(raw.get("role", "")),
                traits=[str(t) for t in raw.get("traits", [])][:5],
                goal=str(raw.get("goal", "")),
            )
    memory.world_rules = [str(r) for r in data.get("world_rules", [])][:5]
    return memory
