"""Story agents and the coordinator that judges them.

Every agent shares one implementation; what makes them different is their spec:
what they care about, which model tier they use, and any extra fields they
attach to a proposal (e.g. the Character agent reports character updates).
"""

from __future__ import annotations

import logging
import random
import string
from dataclasses import dataclass, field

from .llm import LLM, complete_json

log = logging.getLogger(__name__)

TONES = ("tense", "hopeful", "ominous", "melancholic", "triumphant", "mysterious", "peaceful")


@dataclass(frozen=True)
class AgentSpec:
    name: str
    focus: str
    brief: str
    tier: str = "fast"
    temperature: float = 0.8
    extra_fields: dict[str, str] = field(default_factory=dict)


DEFAULT_AGENTS = (
    AgentSpec(
        "Plot",
        "plot",
        "You own the narrative arc: cause and effect, escalation, and pacing of events.",
        tier="smart",
    ),
    AgentSpec(
        "Character",
        "character",
        "You own the characters: motivations, relationships, consistent behaviour and dialogue.",
        tier="smart",
        extra_fields={"character_updates": "object mapping character name to a one-line change in their state"},
    ),
    AgentSpec(
        "Emotion",
        "emotion",
        "You own the emotional rhythm: tension and release, atmosphere, what the reader feels.",
        temperature=0.85,
    ),
    AgentSpec(
        "Visual",
        "visual",
        "You own what the scene looks like: setting, light, composition, concrete imagery.",
    ),
    AgentSpec(
        "Audio",
        "audio",
        "You own what the scene sounds like: ambience, sound cues, the voice of the narration.",
    ),
)


@dataclass
class RoundContext:
    premise: str
    story: str
    cast: str
    world: str
    arc_stage: str
    discussion: list[str]


@dataclass
class Intent:
    agent: str
    intent: str
    concerns: str = ""


@dataclass
class Proposal:
    agent: str
    segment: str
    tone: str = "mysterious"
    extras: dict = field(default_factory=dict)


def _context_block(ctx: RoundContext) -> str:
    discussion = "\n".join(ctx.discussion) or "Nobody has spoken yet."
    return (
        f"Premise: {ctx.premise}\n"
        f"Arc stage: {ctx.arc_stage}\n\n"
        f"Story so far:\n{ctx.story or '(nothing yet - this is the opening)'}\n\n"
        f"Characters:\n{ctx.cast}\n\n"
        f"World rules:\n{ctx.world}\n\n"
        f"Discussion this round:\n{discussion}"
    )


def _normalise_tone(value: object) -> str:
    tone = str(value or "").strip().lower()
    return tone if tone in TONES else "mysterious"


class StoryAgent:
    def __init__(self, spec: AgentSpec, llm: LLM):
        self.spec = spec
        self.llm = llm

    @property
    def name(self) -> str:
        return self.spec.name

    def communicate(self, ctx: RoundContext) -> Intent:
        system = (
            f"You are the {self.spec.name} agent in a writers' room of AI agents. {self.spec.brief}\n"
            "Before anyone writes, say what you want the next passage to do.\n"
            'Return JSON: {"intent": str, "concerns": str}. Keep each under 40 words.'
        )
        data = complete_json(
            self.llm, system, _context_block(ctx), tier=self.spec.tier, temperature=0.7, max_tokens=300
        )
        return Intent(self.name, str(data.get("intent", "")), str(data.get("concerns", "")))

    def propose(self, ctx: RoundContext) -> Proposal:
        extra = "".join(f', "{k}": {desc}' for k, desc in self.spec.extra_fields.items())
        system = (
            f"You are the {self.spec.name} agent in a writers' room of AI agents. {self.spec.brief}\n"
            f"Write the next passage of the story (150-300 words), led by your focus on {self.spec.focus}, "
            "while respecting what the other agents said and the arc stage.\n"
            f'Return JSON: {{"segment": str, "tone": one of {list(TONES)}{extra}}}'
        )
        data = complete_json(
            self.llm,
            system,
            _context_block(ctx),
            tier=self.spec.tier,
            temperature=self.spec.temperature,
            max_tokens=900,
        )
        extras = {k: data[k] for k in self.spec.extra_fields if k in data}
        return Proposal(self.name, str(data.get("segment", "")).strip(), _normalise_tone(data.get("tone")), extras)


@dataclass
class Verdict:
    winner: str
    reasoning: str
    scores: dict[str, float] = field(default_factory=dict)  # keyed by agent name, de-anonymised
    fallback: bool = False
    # Agents in the order the judge saw them, so position bias can be measured later.
    shown_order: list[str] = field(default_factory=list)


@dataclass
class ConsistencyReport:
    consistent: bool
    issues: list[str] = field(default_factory=list)


class Coordinator:
    """Scores proposals against the story so far and picks the one to keep.

    Judging is blind: proposals are shown under neutral labels (A, B, ...) in a
    shuffled order, so the judge cannot favour an agent by name or by position.
    Labels are mapped back to agent names before the verdict leaves this class.
    """

    CRITERIA = ("coherence", "character_consistency", "arc_fit")

    def __init__(self, llm: LLM, rng: random.Random | None = None):
        self.llm = llm
        # Injectable so experiments and tests can fix the shuffle with a seed.
        self.rng = rng or random.Random()

    def judge(self, proposals: list[Proposal], ctx: RoundContext) -> Verdict:
        candidates = [p for p in proposals if p.segment]
        if not candidates:
            raise ValueError("no usable proposals this round")
        if len(candidates) == 1:
            only = candidates[0].agent
            return Verdict(only, "only one usable proposal", fallback=True, shown_order=[only])

        shuffled = candidates[:]
        self.rng.shuffle(shuffled)
        labelled = dict(zip(_labels(len(shuffled)), shuffled, strict=True))
        shown_order = [p.agent for p in shuffled]

        listing = "\n\n".join(f"[{label}] (tone: {p.tone})\n{p.segment}" for label, p in labelled.items())
        system = (
            "You are the coordinator of a writers' room. The proposals are anonymous and listed in "
            "random order; judge only the text. Score each proposal from 1-10 on "
            f"{', '.join(self.CRITERIA)} and pick the best continuation.\n"
            'Return JSON: {"winner": proposal label, "reasoning": str, '
            '"scores": {proposal label: total score}}'
        )
        user = f"{_context_block(ctx)}\n\nProposals:\n{listing}"
        try:
            data = complete_json(self.llm, system, user, tier="smart", temperature=0.2, max_tokens=600)
        except Exception as exc:  # noqa: BLE001 - judging failure should not end the story
            log.warning("Coordinator failed (%s); keeping the longest proposal", exc)
            return self._fallback(candidates, "coordinator unavailable", shown_order)

        label = _parse_label(data.get("winner"))
        if label not in labelled:
            log.warning("Coordinator picked unknown proposal %r; keeping the longest", data.get("winner"))
            return self._fallback(candidates, f"invalid winner {data.get('winner')!r}", shown_order)

        scores = {}
        for raw_label, score in (data.get("scores") or {}).items():
            proposal = labelled.get(_parse_label(raw_label))
            if proposal is None:
                continue
            try:
                scores[proposal.agent] = float(score)
            except (TypeError, ValueError):
                continue
        return Verdict(labelled[label].agent, str(data.get("reasoning", "")), scores, shown_order=shown_order)

    def check_consistency(self, segment: str, ctx: RoundContext) -> ConsistencyReport:
        system = (
            "Check whether the new passage contradicts the story so far, the characters, "
            'or the world rules. Return JSON: {"consistent": bool, "issues": [str]}'
        )
        user = f"{_context_block(ctx)}\n\nNew passage:\n{segment}"
        try:
            data = complete_json(self.llm, system, user, tier="fast", temperature=0.1, max_tokens=300)
        except Exception as exc:  # noqa: BLE001
            log.warning("Consistency check skipped: %s", exc)
            return ConsistencyReport(True)
        return ConsistencyReport(bool(data.get("consistent", True)), [str(i) for i in data.get("issues", [])])

    @staticmethod
    def _fallback(candidates: list[Proposal], reason: str, shown_order: list[str]) -> Verdict:
        longest = max(candidates, key=lambda p: len(p.segment))
        return Verdict(longest.agent, f"fallback ({reason})", fallback=True, shown_order=shown_order)


def _labels(n: int) -> list[str]:
    if n > len(string.ascii_uppercase):
        raise ValueError(f"cannot label {n} proposals")
    return list(string.ascii_uppercase[:n])


def _parse_label(value: object) -> str:
    """Accept "B", "b", "[B]" or "Proposal B" from the judge and return "B"."""
    text = str(value or "").strip().strip("[]").strip()
    if text.lower().startswith("proposal"):
        text = text[len("proposal") :].strip()
    return text.upper()
