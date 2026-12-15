"""The round loop: discuss, propose, judge, check, commit."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field

from .agents import DEFAULT_AGENTS, AgentSpec, Coordinator, Intent, Proposal, RoundContext, StoryAgent, Verdict
from .llm import LLM
from .memory import Segment, StoryMemory, arc_stage, bootstrap_memory

log = logging.getLogger(__name__)

EventHandler = Callable[[str, dict], None]


@dataclass
class RoundResult:
    round: int
    arc_stage: str
    intents: list[Intent]
    proposals: list[Proposal]
    verdict: Verdict
    issues: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """JSON-ready transcript of the round: who said what, who proposed what, and how it was scored."""
        return asdict(self)


class StoryEngine:
    def __init__(
        self,
        llm: LLM,
        agent_specs: Sequence[AgentSpec] = DEFAULT_AGENTS,
        *,
        parallel_proposals: bool = True,
        on_event: EventHandler | None = None,
    ):
        self.llm = llm
        self.agents = [StoryAgent(spec, llm) for spec in agent_specs]
        self.coordinator = Coordinator(llm)
        self.parallel_proposals = parallel_proposals
        self._emit = on_event or (lambda _event, _data: None)

    def start(self, prompt: str) -> StoryMemory:
        memory = bootstrap_memory(self.llm, prompt)
        self._emit("bootstrap", {"characters": list(memory.characters), "world_rules": memory.world_rules})
        return memory

    def write(self, prompt: str, rounds: int) -> tuple[StoryMemory, list[RoundResult]]:
        memory = self.start(prompt)
        results = self.continue_story(memory, rounds)
        return memory, results

    def continue_story(self, memory: StoryMemory, rounds: int, planned_total: int | None = None) -> list[RoundResult]:
        """Run `rounds` more rounds. `planned_total` sets where the arc ends (default: after these rounds)."""
        total = planned_total or memory.rounds_done + rounds
        return [self.run_round(memory, total) for _ in range(rounds)]

    def run_round(self, memory: StoryMemory, planned_total: int) -> RoundResult:
        round_number = memory.rounds_done + 1
        stage = arc_stage(memory.rounds_done, planned_total)
        ctx = RoundContext(
            premise=memory.prompt,
            story=memory.recent_text(),
            cast=memory.cast_summary(),
            world=memory.world_summary(),
            arc_stage=stage,
            discussion=[],
        )
        self._emit("round_start", {"round": round_number, "arc_stage": stage})

        # Agents speak in turn so each one can react to the ones before it.
        intents = []
        for agent in self.agents:
            try:
                intent = agent.communicate(ctx)
            except Exception as exc:  # noqa: BLE001 - one quiet agent should not stop the room
                log.warning("%s could not communicate: %s", agent.name, exc)
                continue
            intents.append(intent)
            ctx.discussion.append(f"[{intent.agent}] {intent.intent}")
            self._emit("intent", {"agent": intent.agent, "intent": intent.intent})

        proposals = self._collect_proposals(ctx)
        if not proposals:
            raise RuntimeError(f"round {round_number}: no agent produced a proposal")

        verdict = self.coordinator.judge(proposals, ctx)
        chosen = next(p for p in proposals if p.agent == verdict.winner)
        report = self.coordinator.check_consistency(chosen.segment, ctx)
        if not report.consistent:
            log.info("Round %d consistency issues: %s", round_number, report.issues)

        memory.add_segment(Segment(round_number, chosen.agent, stage, chosen.tone, chosen.segment))
        for name, note in (chosen.extras.get("character_updates") or {}).items():
            memory.note_character(str(name), str(note))

        self._emit(
            "round_end",
            {"round": round_number, "winner": verdict.winner, "reasoning": verdict.reasoning, "issues": report.issues},
        )
        return RoundResult(round_number, stage, intents, proposals, verdict, report.issues)

    def _collect_proposals(self, ctx: RoundContext) -> list[Proposal]:
        # All agents see the same finished discussion, so proposals are independent and can run concurrently.
        def attempt(agent: StoryAgent) -> Proposal | None:
            try:
                return agent.propose(ctx)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s could not propose: %s", agent.name, exc)
                return None

        if self.parallel_proposals:
            with ThreadPoolExecutor(max_workers=len(self.agents)) as pool:
                results = list(pool.map(attempt, self.agents))
        else:
            results = [attempt(agent) for agent in self.agents]

        proposals = [p for p in results if p and p.segment]
        for p in proposals:
            self._emit("proposal", {"agent": p.agent, "tone": p.tone, "words": len(p.segment.split())})
        return proposals
