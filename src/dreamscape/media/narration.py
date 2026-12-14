"""Local text-to-speech with Kokoro: a narrator voice plus a distinct voice per speaking character."""

from __future__ import annotations

import logging
from pathlib import Path

from ..scenes import Scene

log = logging.getLogger(__name__)

MODEL_FILE = "kokoro-v1.0.onnx"
VOICES_FILE = "voices-v1.0.bin"

NARRATOR_VOICES = {
    "calm": "af_sarah",
    "dramatic": "am_michael",
    "urgent": "am_adam",
    "whispered": "af_bella",
    "melancholic": "bf_emma",
}
CHARACTER_VOICES = ("am_adam", "af_bella", "bm_george", "bf_emma", "am_michael", "af_nicole")
PAUSE_SECONDS = 0.35


class Narrator:
    def __init__(self, models_dir: Path):
        model, voices = models_dir / MODEL_FILE, models_dir / VOICES_FILE
        if not model.exists() or not voices.exists():
            raise FileNotFoundError(
                f"Kokoro model files not found in {models_dir}. Run: python scripts/download_models.py"
            )
        from kokoro_onnx import Kokoro

        self._tts = Kokoro(str(model), str(voices))
        self._character_voices: dict[str, str] = {}

    def voice_for(self, speaker: str) -> str:
        if speaker not in self._character_voices:
            self._character_voices[speaker] = CHARACTER_VOICES[len(self._character_voices) % len(CHARACTER_VOICES)]
        return self._character_voices[speaker]

    def narrate(self, scene: Scene, out_dir: Path) -> Path:
        """Narration first, then the scene's dialogue lines in each speaker's voice."""
        import numpy as np
        import soundfile as sf

        parts = [(scene.text, NARRATOR_VOICES.get(scene.narration_style, "af_sarah"))]
        parts += [(d.line, self.voice_for(d.speaker)) for d in scene.dialogue]

        chunks, rate = [], 24_000
        for text, voice in parts:
            if not text.strip():
                continue
            samples, rate = self._tts.create(text, voice=voice, speed=1.0, lang="en-us")
            chunks += [samples, np.zeros(int(rate * PAUSE_SECONDS), dtype=samples.dtype)]

        out = out_dir / f"scene_{scene.index:02d}.wav"
        sf.write(out, np.concatenate(chunks) if chunks else np.zeros(rate, dtype="float32"), rate)
        return out
