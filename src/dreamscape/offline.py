"""A canned LLM for running the whole pipeline without API keys (demos and tests).

It recognises each kind of request by its system prompt and returns valid,
deterministic JSON. The writing is filler: this exercises the plumbing, not the model.
"""

from __future__ import annotations

import json
import re
from itertools import count


class OfflineLLM:
    def __init__(self) -> None:
        self._counter = count(1)
        self.calls = 0

    def complete(self, system, user, *, tier="fast", temperature=0.7, max_tokens=1024, json_mode=False) -> str:
        self.calls += 1
        n = next(self._counter)
        agent = _agent_name(system)
        if "starting cast" in system:
            return _dump(
                characters=[
                    {
                        "name": "Mira",
                        "role": "protagonist",
                        "traits": ["curious", "stubborn"],
                        "goal": "find the signal",
                    }
                ],
                world_rules=["Machines can dream but cannot lie."],
            )
        if "say what you want" in system:
            return _dump(intent=f"{agent} wants the next passage to raise the stakes", concerns="")
        if "Write the next passage" in system:
            text = (
                f"Passage {n}. Mira followed the faint signal through the quiet city, "
                f"and the {agent.lower()} of the moment pressed in around her."
            )
            extra = {}
            if agent == "Character":
                extra = {"character_updates": {"Mira": f"more determined after passage {n}"}}
            return _dump(segment=text, tone="mysterious", **extra)
        if "coordinator of a writers' room" in system:
            agents = re.findall(r"^\[(\w+)\] \(tone:", user, flags=re.MULTILINE)
            return _dump(winner=agents[n % len(agents)] if agents else "Plot", reasoning="offline pick", scores={})
        if "continuity editor" in system:
            passage = user.split("Passage to revise:\n", 1)[-1].split("\n\nContinuity issues:", 1)[0]
            return _dump(segment=f"{passage.strip()} (revised)")
        if "contradicts" in system:
            return _dump(consistent=True, issues=[])
        if "Split the story" in system:
            paragraphs = [p for p in user.split("\n\n") if p.strip()]
            half = max(1, len(paragraphs) // 2)
            groups = [paragraphs[:half], paragraphs[half:]] if len(paragraphs) > 1 else [paragraphs]
            return _dump(scenes=[{"title": f"Part {i}", "text": "\n\n".join(g)} for i, g in enumerate(groups, 1) if g])
        if "preparing a story scene" in system:
            return _dump(
                location="the quiet city",
                time_of_day="night",
                tone="mysterious",
                tension=4 + n % 5,
                narration_style="calm",
                dialogue=[{"speaker": "Mira", "line": "Is anyone still listening?"}],
                visual_prompt="a lone figure in a rain-soaked neon city at night, soft reflections, wide shot",
            )
        return _dump(text="ok")


def _agent_name(system: str) -> str:
    match = re.search(r"You are the (\w+) agent", system)
    return match.group(1) if match else "Agent"


def _dump(**payload) -> str:
    return json.dumps(payload)
