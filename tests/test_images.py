import pytest

pytest.importorskip("PIL")

from PIL import Image  # noqa: E402

from dreamscape.media.images import LocalDiffusion, make_backend, render_image, story_seed  # noqa: E402
from dreamscape.scenes import Scene  # noqa: E402

SCENE = Scene(index=3, title="The Signal", text="...", visual_prompt="a lighthouse at night", tone="ominous")


class RecordingBackend:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def generate(self, prompt, seed, out):
        self.calls.append((prompt, seed))
        if self.fail:
            raise RuntimeError("out of memory")
        Image.new("RGB", (64, 64), "red").save(out)


def test_backend_gets_scene_prompt_and_story_seed(tmp_path):
    backend = RecordingBackend()
    out = render_image(SCENE, tmp_path, "abcd1234", backend)
    prompt, seed = backend.calls[0]
    assert prompt.startswith("a lighthouse at night")
    assert seed == story_seed("abcd1234") + 3
    assert Image.open(out).size == (64, 64)


def test_failed_generation_falls_back_to_placeholder(tmp_path):
    out = render_image(SCENE, tmp_path, "abcd1234", RecordingBackend(fail=True))
    assert Image.open(out).size == (1024, 1024)


def test_placeholder_backend_skips_generation(tmp_path):
    assert make_backend("placeholder") is None
    assert Image.open(render_image(SCENE, tmp_path, "abcd1234", None)).size == (1024, 1024)


def test_unknown_backend_is_rejected():
    with pytest.raises(ValueError, match="unknown image backend"):
        make_backend("dalle")


def test_auto_without_gpu_uses_placeholder(monkeypatch):
    monkeypatch.setattr("dreamscape.media.images.gpu_available", lambda: False)
    assert make_backend("auto") is None


def test_model_load_failure_is_not_retried_per_scene(monkeypatch, tmp_path):
    loads = []

    def failing_load(self):
        loads.append(1)
        raise RuntimeError("CUDA GPU not available")

    monkeypatch.setattr(LocalDiffusion, "_load", failing_load)
    backend = LocalDiffusion()
    for i in range(3):
        with pytest.raises(RuntimeError):
            backend.generate("p", i, tmp_path / f"{i}.png")
    assert len(loads) == 1
