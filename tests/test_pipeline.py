import pytest

from dreamscape.cli import main
from dreamscape.offline import OfflineLLM
from dreamscape.pipeline import make_scenes, render, write_story


def test_write_and_scene_files(tmp_path):
    llm = OfflineLLM()
    run = write_story(llm, "A lighthouse keeper hears a voice", 3, tmp_path)
    scenes = make_scenes(llm, run)

    assert run.story_file.exists() and (run.path / "story.md").exists()
    assert run.load_story().rounds_done == 3
    assert run.load_scenes() == scenes


def test_write_story_saves_round_transcripts(tmp_path):
    run = write_story(OfflineLLM(), "premise", 3, tmp_path)
    rounds = run.load_rounds()
    story = run.load_story()

    assert [r["round"] for r in rounds] == [1, 2, 3]
    for record, segment in zip(rounds, story.segments, strict=True):
        agents = {p["agent"] for p in record["proposals"]}
        assert {i["agent"] for i in record["intents"]} == agents
        assert all(p["segment"] and p["tone"] for p in record["proposals"])
        verdict = record["verdict"]
        assert verdict["winner"] == segment.agent  # transcript agrees with the committed story
        assert sorted(verdict["shown_order"]) == sorted(agents)
        assert {"reasoning", "scores", "fallback"} <= verdict.keys()
        assert record["arc_stage"] == segment.arc_stage


def test_render_offline_produces_video(tmp_path):
    pytest.importorskip("PIL")
    pytest.importorskip("imageio_ffmpeg")
    llm = OfflineLLM()
    run = write_story(llm, "premise", 2, tmp_path)
    make_scenes(llm, run)

    video = render(run, tmp_path / "models", narrate=False, image_backend="placeholder")
    assert video.exists() and video.stat().st_size > 10_000


def test_cli_offline_write(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DREAMSCAPE_OUTPUT_DIR", str(tmp_path))
    assert main(["--offline", "write", "premise", "--rounds", "2"]) == 0
    assert "story saved" in capsys.readouterr().out


def test_cli_without_keys_fails_cleanly(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here
    assert main(["write", "premise"]) == 1
    assert "GROQ_API_KEY" in capsys.readouterr().err


def test_failed_story_leaves_no_empty_run_folder(tmp_path):
    class Broken:
        def complete(self, *args, **kwargs):
            raise RuntimeError("provider down")

    with pytest.raises(RuntimeError):
        write_story(Broken(), "premise", 2, tmp_path)
    assert list(tmp_path.iterdir()) == []
