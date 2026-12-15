import json

import pytest

from dreamscape.agents import DEFAULT_AGENTS, Coordinator, Proposal, RoundContext
from dreamscape.engine import StoryEngine
from dreamscape.memory import StoryMemory, arc_stage
from dreamscape.offline import OfflineLLM


def test_story_runs_and_grows():
    engine = StoryEngine(OfflineLLM())
    memory, results = engine.write("A robot learns to paint", rounds=3)

    assert memory.rounds_done == 3
    assert len(results) == 3
    assert "Mira" in memory.characters
    assert memory.world_rules
    assert all(r.verdict.winner in {s.name for s in DEFAULT_AGENTS} for r in results)


def test_arc_progresses_to_resolution():
    stages = [arc_stage(i, 5) for i in range(5)]
    assert stages == ["exposition", "rising_action", "climax", "falling_action", "resolution"]
    assert arc_stage(0, 0) == "exposition"


def test_short_stories_still_reach_climax():
    assert [arc_stage(i, 3) for i in range(3)] == ["exposition", "climax", "resolution"]
    assert arc_stage(9, 10) == "resolution"


def test_continue_story_extends_existing_memory():
    engine = StoryEngine(OfflineLLM(), parallel_proposals=False)
    memory, _ = engine.write("premise", rounds=2)
    engine.continue_story(memory, 2)
    assert memory.rounds_done == 4
    assert [s.round for s in memory.segments] == [1, 2, 3, 4]


def test_events_are_emitted():
    events = []
    StoryEngine(OfflineLLM(), on_event=lambda e, d: events.append(e)).write("premise", rounds=1)
    assert events[0] == "bootstrap"
    assert events.count("intent") == len(DEFAULT_AGENTS)
    assert events[-1] == "round_end"


def test_memory_round_trips_through_dict():
    memory, _ = StoryEngine(OfflineLLM()).write("premise", rounds=2)
    restored = StoryMemory.from_dict(json.loads(json.dumps(memory.to_dict())))
    assert restored.text() == memory.text()
    assert restored.characters.keys() == memory.characters.keys()


class ScriptedLLM:
    def __init__(self, reply):
        self.reply = reply

    def complete(self, system, user, **kwargs):
        return self.reply


CTX = RoundContext("premise", "", "", "", "exposition", [])
PROPOSALS = [Proposal("Plot", "short"), Proposal("Emotion", "a much longer passage of text")]


def test_coordinator_rejects_invented_agent_names():
    verdict = Coordinator(ScriptedLLM('{"winner": "Narrator", "reasoning": "x"}')).judge(PROPOSALS, CTX)
    assert verdict.fallback
    assert verdict.winner == "Emotion"


def test_coordinator_survives_garbage_output():
    verdict = Coordinator(ScriptedLLM("not json at all")).judge(PROPOSALS, CTX)
    assert verdict.fallback
    assert verdict.winner == "Emotion"


def test_coordinator_accepts_valid_choice():
    reply = '{"winner": "Plot", "reasoning": "tight", "scores": {"Plot": 27, "Emotion": "n/a"}}'
    verdict = Coordinator(ScriptedLLM(reply)).judge(PROPOSALS, CTX)
    assert verdict.winner == "Plot" and not verdict.fallback
    assert verdict.scores == {"Plot": 27.0}


def test_round_fails_loudly_when_every_agent_fails():
    class Broken:
        def complete(self, *args, **kwargs):
            raise RuntimeError("provider down")

    memory = StoryMemory(prompt="premise")
    with pytest.raises(RuntimeError, match="no agent produced a proposal"):
        StoryEngine(Broken()).run_round(memory, planned_total=3)


class InconsistentOfflineLLM(OfflineLLM):
    """OfflineLLM whose consistency checker flags every unrevised passage as a contradiction."""

    def __init__(self, revision_reply: str | None = None, fixed_by_revision: bool = True):
        super().__init__()
        self.revision_reply = revision_reply
        self.fixed_by_revision = fixed_by_revision
        self.revise_calls = 0
        self.check_calls = 0

    def complete(self, system, user, **kwargs):
        if "continuity editor" in system:
            self.revise_calls += 1
            if self.revision_reply is not None:
                return self.revision_reply
        if "contradicts" in system:
            self.check_calls += 1
            passage = user.split("New passage:\n", 1)[-1]
            if self.fixed_by_revision and passage.endswith("(revised)"):
                return json.dumps({"consistent": True, "issues": []})
            return json.dumps({"consistent": False, "issues": ["Mira was blind in round 1"]})
        return super().complete(system, user, **kwargs)


def test_inconsistent_winner_is_revised_before_memory():
    llm = InconsistentOfflineLLM()
    events = []
    engine = StoryEngine(llm, parallel_proposals=False, on_event=lambda e, d: events.append((e, d)))
    memory = engine.start("premise")
    result = engine.run_round(memory, planned_total=3)

    assert llm.revise_calls == 1
    assert llm.check_calls == 2  # original check + one re-check, no loop
    assert result.revised
    assert result.issues == ["Mira was blind in round 1"]
    assert result.remaining_issues == []
    assert memory.segments[-1].text.endswith("(revised)")
    assert result.original_segment and not result.original_segment.endswith("(revised)")
    winner = next(p for p in result.proposals if p.agent == result.verdict.winner)
    assert result.original_segment == winner.segment
    assert memory.segments[-1].agent == winner.agent
    names = [e for e, _ in events]
    assert names.index("revision") < names.index("round_end")
    round_end = dict(events)["round_end"]
    assert round_end["revised"] and round_end["remaining_issues"] == []


def test_revision_happens_only_once_even_if_issues_remain():
    llm = InconsistentOfflineLLM(fixed_by_revision=False)
    engine = StoryEngine(llm, parallel_proposals=False)
    memory = engine.start("premise")
    result = engine.run_round(memory, planned_total=3)

    assert llm.revise_calls == 1
    assert result.revised
    assert result.remaining_issues == ["Mira was blind in round 1"]
    assert memory.segments[-1].text.endswith("(revised)")


@pytest.mark.parametrize("reply", ["not json at all", '{"segment": ""}', '{"segment": "   "}'])
def test_failed_revision_keeps_original_draft(reply):
    llm = InconsistentOfflineLLM(revision_reply=reply)
    engine = StoryEngine(llm, parallel_proposals=False)
    memory = engine.start("premise")
    result = engine.run_round(memory, planned_total=3)

    winner = next(p for p in result.proposals if p.agent == result.verdict.winner)
    assert not result.revised
    assert result.original_segment is None
    assert result.remaining_issues == result.issues
    assert memory.segments[-1].text == winner.segment
    assert llm.check_calls == 1  # nothing new to re-check


def test_consistent_winner_is_not_revised():
    # Plain OfflineLLM always reports the passage as consistent.
    engine = StoryEngine(OfflineLLM(), parallel_proposals=False)
    memory = engine.start("premise")
    result = engine.run_round(memory, planned_total=3)
    winner = next(p for p in result.proposals if p.agent == result.verdict.winner)
    assert not result.revised and result.remaining_issues == []
    assert memory.segments[-1].text == winner.segment


def test_revision_can_be_disabled():
    llm = InconsistentOfflineLLM()
    engine = StoryEngine(llm, parallel_proposals=False, revise_on_inconsistency=False)
    memory = engine.start("premise")
    result = engine.run_round(memory, planned_total=3)
    assert llm.revise_calls == 0
    assert not result.revised
    assert result.remaining_issues == result.issues == ["Mira was blind in round 1"]


def test_coordinator_revise_returns_none_when_llm_fails():
    class Broken:
        def complete(self, *args, **kwargs):
            raise RuntimeError("provider down")

    assert Coordinator(Broken()).revise("text", ["issue"], CTX) is None
