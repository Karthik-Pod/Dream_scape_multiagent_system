import json
import random
import re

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


class RecordingJudge:
    """Picks whichever proposal contains `pick_text`, answering by label like a blind judge must."""

    def __init__(self, pick_text, winner_format="{}"):
        self.pick_text = pick_text
        self.winner_format = winner_format
        self.prompts = []

    def complete(self, system, user, **kwargs):
        self.prompts.append((system, user))
        blocks = re.findall(r"^\[(\w+)\] \(tone: \w+\)\n(.*)$", user, flags=re.MULTILINE)
        label = next(lbl for lbl, text in blocks if self.pick_text in text)
        scores = {lbl: (27 if lbl == label else 12) for lbl, _ in blocks}
        scores["Z"] = 99  # a label that was never shown is ignored
        return json.dumps({"winner": self.winner_format.format(label), "reasoning": "tight", "scores": scores})


def test_coordinator_accepts_valid_label_and_maps_back_to_agent():
    verdict = Coordinator(RecordingJudge("short"), rng=random.Random(0)).judge(PROPOSALS, CTX)
    assert verdict.winner == "Plot" and not verdict.fallback
    assert verdict.scores == {"Plot": 27.0, "Emotion": 12.0}
    assert sorted(verdict.shown_order) == ["Emotion", "Plot"]


@pytest.mark.parametrize("fmt", ["{}", "Proposal {}", "[{}]", " {} "])
def test_coordinator_tolerates_label_formatting(fmt):
    verdict = Coordinator(RecordingJudge("longer", fmt), rng=random.Random(1)).judge(PROPOSALS, CTX)
    assert verdict.winner == "Emotion" and not verdict.fallback


def test_judge_never_sees_agent_names():
    judge = RecordingJudge("short")
    Coordinator(judge, rng=random.Random(0)).judge(PROPOSALS, CTX)
    system, user = judge.prompts[0]
    listing = user.split("Proposals:", 1)[1]
    for spec in DEFAULT_AGENTS:
        assert f"[{spec.name}]" not in listing
    assert "agent name" not in system


def test_judge_shuffles_presentation_order():
    proposals = [Proposal(spec.name, f"passage by {spec.name}") for spec in DEFAULT_AGENTS]
    coordinator = Coordinator(RecordingJudge("passage"), rng=random.Random(42))
    orders = {tuple(coordinator.judge(proposals, CTX).shown_order) for _ in range(20)}
    assert len(orders) > 1  # not a fixed order
    assert all(sorted(o) == sorted(s.name for s in DEFAULT_AGENTS) for o in orders)


def test_judge_shuffle_is_reproducible_with_a_seed():
    proposals = [Proposal(spec.name, f"passage by {spec.name}") for spec in DEFAULT_AGENTS]
    first = Coordinator(RecordingJudge("passage"), rng=random.Random(7)).judge(proposals, CTX)
    second = Coordinator(RecordingJudge("passage"), rng=random.Random(7)).judge(proposals, CTX)
    assert first.shown_order == second.shown_order


def test_fallback_still_records_shown_order():
    verdict = Coordinator(ScriptedLLM("not json at all"), rng=random.Random(0)).judge(PROPOSALS, CTX)
    assert verdict.fallback and sorted(verdict.shown_order) == ["Emotion", "Plot"]


def test_round_fails_loudly_when_every_agent_fails():
    class Broken:
        def complete(self, *args, **kwargs):
            raise RuntimeError("provider down")

    memory = StoryMemory(prompt="premise")
    with pytest.raises(RuntimeError, match="no agent produced a proposal"):
        StoryEngine(Broken()).run_round(memory, planned_total=3)
