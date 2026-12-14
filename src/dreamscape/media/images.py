"""Scene illustrations, generated locally on the GPU, with a placeholder card as the fallback."""

from __future__ import annotations

import hashlib
import importlib.util
import logging
from pathlib import Path
from typing import Protocol

from ..scenes import Scene

log = logging.getLogger(__name__)

STYLE_SUFFIX = "cinematic illustration, detailed, consistent art style"
BACKENDS = ("auto", "local", "placeholder")

TONE_COLOURS = {
    "tense": ((20, 20, 40), (90, 25, 25)),
    "ominous": ((10, 10, 20), (45, 10, 55)),
    "hopeful": ((25, 45, 85), (205, 155, 60)),
    "melancholic": ((30, 30, 50), (70, 70, 95)),
    "mysterious": ((10, 20, 40), (45, 25, 85)),
    "triumphant": ((45, 25, 10), (185, 125, 25)),
    "peaceful": ((20, 60, 80), (85, 165, 125)),
}


class ImageBackend(Protocol):
    def generate(self, prompt: str, seed: int, out: Path) -> None: ...


class LocalDiffusion:
    """SDXL-Turbo through diffusers: a few denoising steps, so each image takes seconds on a laptop GPU.

    The model (~7 GB) is downloaded from Hugging Face on first use and cached.
    """

    MODEL_ID = "stabilityai/sdxl-turbo"
    LOW_VRAM_GB = 10  # below this, keep idle model parts in system RAM

    def __init__(self, model_id: str = MODEL_ID, steps: int = 4, size: int = 512):
        self.model_id = model_id
        self.steps = steps
        self.size = size
        self._pipe = None
        self._load_error: Exception | None = None

    def _load(self):
        import torch
        from diffusers import AutoPipelineForText2Image

        if not torch.cuda.is_available():
            raise RuntimeError("CUDA GPU not available")
        pipe = AutoPipelineForText2Image.from_pretrained(self.model_id, torch_dtype=torch.float16, variant="fp16")
        vram_gb = torch.cuda.get_device_properties(0).total_memory / 1024**3
        if vram_gb < self.LOW_VRAM_GB:
            pipe.enable_model_cpu_offload()
        else:
            pipe.to("cuda")
        pipe.set_progress_bar_config(disable=True)
        log.info("Loaded %s (%.0f GB VRAM)", self.model_id, vram_gb)
        return pipe

    def generate(self, prompt: str, seed: int, out: Path) -> None:
        if self._load_error is not None:
            raise self._load_error  # don't retry a multi-GB load for every scene
        if self._pipe is None:
            try:
                self._pipe = self._load()
            except Exception as exc:
                self._load_error = exc
                raise

        import torch

        image = self._pipe(
            prompt=prompt,
            num_inference_steps=self.steps,
            guidance_scale=0.0,  # SDXL-Turbo is trained to work without classifier-free guidance
            width=self.size,
            height=self.size,
            generator=torch.Generator("cpu").manual_seed(seed),
        ).images[0]
        image.save(out)


def gpu_available() -> bool:
    if importlib.util.find_spec("diffusers") is None or importlib.util.find_spec("torch") is None:
        return False
    import torch

    return torch.cuda.is_available()


def make_backend(name: str) -> ImageBackend | None:
    """None means placeholder cards only."""
    if name not in BACKENDS:
        raise ValueError(f"unknown image backend {name!r}; choose from {', '.join(BACKENDS)}")
    if name == "placeholder":
        return None
    if name == "auto" and not gpu_available():
        log.warning('No CUDA GPU with diffusers found; using placeholder images. See README "GPU images".')
        return None
    return LocalDiffusion()


def story_seed(story_id: str) -> int:
    """Same base seed for every scene of a story keeps the art style more consistent."""
    return int(hashlib.sha256(story_id.encode()).hexdigest(), 16) % 1_000_000


def placeholder(scene: Scene, out: Path, size: int = 1024) -> None:
    """A tone-coloured gradient card with the scene title, so the pipeline can always finish."""
    from PIL import Image, ImageDraw, ImageFont

    top, bottom = TONE_COLOURS.get(scene.tone, TONE_COLOURS["mysterious"])
    image = Image.new("RGB", (size, size))
    draw = ImageDraw.Draw(image)
    for y in range(size):
        t = y / (size - 1)
        colour = tuple(int(a + (b - a) * t) for a, b in zip(top, bottom, strict=True))
        draw.line([(0, y), (size, y)], fill=colour)
    font = ImageFont.load_default(size=size // 18)
    draw.text((size // 2, size // 2), scene.title[:40], fill=(240, 240, 240), font=font, anchor="mm")
    image.save(out)


def render_image(scene: Scene, out_dir: Path, story_id: str, backend: ImageBackend | None) -> Path:
    out = out_dir / f"scene_{scene.index:02d}.png"
    if backend is not None:
        prompt = f"{scene.visual_prompt or scene.title}, {STYLE_SUFFIX}"
        try:
            backend.generate(prompt, story_seed(story_id) + scene.index, out)
            return out
        except Exception as exc:  # noqa: BLE001 - any generation failure falls back to a card
            log.warning("Image generation failed for scene %d (%s); using a placeholder", scene.index, exc)
    placeholder(scene, out)
    return out
