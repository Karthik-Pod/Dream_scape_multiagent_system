"""Story agents and the coordinator that judges them.

Every agent shares one implementation; what makes them different is their spec:
what they care about, which model tier they use, and any extra fields they
attach to a proposal (e.g. the Character agent reports character updates).
"""

from __future__ import annotations

import logging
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
    scores: dict[str, float] = field(default_factory=dict)
    fallback: bool = False


@dataclass
class ConsistencyReport:
    consistent: bool
    issues: list[str] = field(default_factory=list)


class Coordinator:
    """Scores proposals against the story so far and picks the one to keep."""

    CRITERIA = ("coherence", "character_consistency", "arc_fit")

    def __init__(self, llm: LLM):
        self.llm = llm

    def judge(self, proposals: list[Proposal], ctx: RoundContext) -> Verdict:
        candidates = [p for p in proposals if p.segment]
        if not candidates:
            raise ValueError("no usable proposals this round")
        if len(candidates) == 1:
            return Verdict(candidates[0].agent, "only one usable proposal", fallback=True)

        listing = "\n\n".join(f"[{p.agent}] (tone: {p.tone})\n{p.segment}" for p in candidates)
        system = (
            "You are the coordinator of a writers' room. Score each proposal from 1-10 on "
            f"{', '.join(self.CRITERIA)} and pick the best continuation.\n"
            'Return JSON: {"winner": agent name, "reasoning": str, '
            '"scores": {agent name: total score}}'
        )
        user = f"{_context_block(ctx)}\n\nProposals:\n{listing}"
        names = {p.agent for p in candidates}
        try:
            data = complete_json(self.llm, system, user, tier="smart", temperature=0.2, max_tokens=600)
        except Exception as exc:  # noqa: BLE001 - judging failure should not end the story
            log.warning("Coordinator failed (%s); keeping the longest proposal", exc)
            return self._fallback(candidates, "coordinator unavailable")

        winner = str(data.get("winner", "")).strip()
        if winner not in names:
            log.warning("Coordinator picked unknown agent %r; keeping the longest proposal", winner)
            return self._fallback(candidates, f"invalid winner {winner!r}")

        scores = {}
        for agent, score in (data.get("scores") or {}).items():
            try:
                scores[str(agent)] = float(score)
            except (TypeError, ValueError):
                continue
        return Verdict(winner, str(data.get("reasoning", "")), scores)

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

    def revise(self, segment: str, issues: list[str], ctx: RoundContext) -> str | None:
        """Rewrite `segment` so it no longer has `issues`. Returns None if no usable revision came back.

        The edit is deliberately minimal: the passage already won the vote, so we fix the
        contradictions and keep its voice, events and length rather than writing a new one.
        """
        listed = "\n".join(f"- {issue}" for issue in issues) or "- (unspecified contradiction)"
        system = (
            "You are the continuity editor of a writers' room. Revise the passage so it fixes the listed "
            "continuity issues against the story so far, the characters and the world rules. Change as little "
            "as possible: keep its events, voice, tone and roughly its length.\n"
            'Return JSON: {"segment": str}'
        )
        user = f"{_context_block(ctx)}\n\nPassage to revise:\n{segment}\n\nContinuity issues:\n{listed}"
        try:
            data = complete_json(self.llm, system, user, tier="smart", temperature=0.3, max_tokens=900)
        except Exception as exc:  # noqa: BLE001 - a failed revision keeps the original passage
            log.warning("Revision skipped: %s", exc)
            return None
        revised = str(data.get("segment", "")).strip()
        return revised or None

    @staticmethod
    def _fallback(candidates: list[Proposal], reason: str) -> Verdict:
        longest = max(candidates, key=lambda p: len(p.segment))
        return Verdict(longest.agent, f"fallback ({reason})", fallback=True)
