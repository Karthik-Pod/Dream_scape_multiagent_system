import json

from dreamscape.memory import Segment, StoryMemory
from dreamscape.offline import OfflineLLM
from dreamscape.scenes import Scene, build_scenes, paragraph_scenes, split_into_scenes, structure_scene

STORY = "\n\n".join(f"Paragraph {i} with a handful of words in it." for i in range(1, 7))


class ScriptedLLM:
    def __init__(self, reply):
        self.reply = reply

    def complete(self, system, user, **kwargs):
        return self.reply


def test_paragraph_scenes_groups_everything():
    scenes = paragraph_scenes(STORY, target=3)
    assert len(scenes) == 3
    assert "\n\n".join(text for _, text in scenes) == STORY


def test_split_falls_back_when_model_summarises():
    summary = json.dumps({"scenes": [{"title": "A", "text": "tiny"}, {"title": "B", "text": "summary"}]})
    scenes = split_into_scenes(ScriptedLLM(summary), STORY)
    assert sum(len(t.split()) for _, t in scenes) == len(STORY.split())


def test_split_falls_back_on_too_many_scenes():
    many = json.dumps({"scenes": [{"title": str(i), "text": f"Paragraph {i}"} for i in range(12)]})
    assert len(split_into_scenes(ScriptedLLM(many), STORY)) <= 8


def test_scene_fields_are_normalised():
    scene = Scene(index=1, title="t", text="x", tone="EERIE", tension="15", narration_style="shouted")
    assert (scene.tone, scene.tension, scene.narration_style) == ("mysterious", 10, "calm")


def test_structure_scene_drops_unknown_and_malformed_fields():
    reply = json.dumps({"tone": "tense", "dialogue": [{"speaker": "A", "line": "hi"}, {"speaker": "B"}], "made_up": 1})
    scene = structure_scene(ScriptedLLM(reply), 1, "Title", "text", "")
    assert scene.tone == "tense"
    assert [d.speaker for d in scene.dialogue] == ["A"]


def test_structure_scene_has_safe_default():
    scene = structure_scene(ScriptedLLM("broken"), 2, "Title", "Some text", "")
    assert scene.index == 2 and scene.visual_prompt.startswith("Title")


def test_build_scenes_end_to_end_offline():
    segments = [Segment(i, "Plot", "exposition", "tense", f"Part {i}.") for i in range(4)]
    memory = StoryMemory(prompt="p", segments=segments)
    scenes = build_scenes(OfflineLLM(), memory)
    assert [s.index for s in scenes] == list(range(1, len(scenes) + 1))
    assert all(s.visual_prompt for s in scenes)
