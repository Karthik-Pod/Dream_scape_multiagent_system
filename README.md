# DreamScape

A writers' room of LLM agents. Five agents with different responsibilities (plot, character,
emotion, visuals, sound) discuss each passage, each propose a continuation, and a coordinator
keeps the best one. The finished story can then be split into scenes and rendered as an
illustrated, narrated video.

Published at IEEE ICFST 2026. This repository is version 2: a rewrite of the original
code with a smaller dependency footprint, working fallbacks and tests.

## How a round works

```
             shared memory: story so far, cast, world rules, arc stage
                                      |
   1. discuss   Plot -> Character -> Emotion -> Visual -> Audio
                (in turn, each agent sees what the previous ones said)
                                      |
   2. propose   all five write a passage            (concurrently)
                                      |
   3. judge     Coordinator scores coherence, character consistency, arc fit
                (blind: proposals are unlabelled and shuffled)
                                      |
   4. check     consistency check of the kept passage against memory
                                      |
   5. commit    passage appended; character notes updated
```

Before round 1, a bootstrap step pulls the initial characters and world rules out of the
premise, so agents have something concrete to stay consistent with. The arc stage moves
from exposition to resolution over the planned number of rounds; the first round is always
exposition and the last always resolution.

After writing, the media pipeline is:

```
story -> scenes (setting, tone, tension, dialogue, image prompt)
      -> images (SDXL-Turbo on the local GPU, seeded per story; placeholder cards without a GPU)
      -> narration (Kokoro TTS, local; narrator + one voice per character)
      -> video (ffmpeg: slow zoom per scene, timed to its narration)
```

## Setup

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[media,api,dev]"
cp .env.example .env               # add GROQ_API_KEY and/or GEMINI_API_KEY
python scripts/download_models.py  # Kokoro TTS model, ~340 MB, only needed for narration
```

Only `pip install -e .` and one API key are needed to write stories. `media` adds
narration and video; `api` adds the web server; `gpu` adds local image generation.

### GPU images

Scene images are generated locally with SDXL-Turbo (about 7 GB, downloaded on first use).
Any NVIDIA GPU with 8 GB of VRAM works; on cards under 10 GB, idle parts of the model are
kept in system RAM. Install PyTorch with CUDA first, then the extra:

```bash
pip install torch --index-url https://download.pytorch.org/whl/cu128   # RTX 50-series needs CUDA 12.8+
pip install -e ".[gpu]"
python -c "import torch; print(torch.cuda.is_available(), torch.cuda.get_device_name(0))"
```

Without a GPU, scenes get tone-coloured title cards instead (`--images placeholder` forces
this). SDXL-Turbo is released under Stability AI's community license; check it before any
commercial use.

## Usage

```bash
dreamscape write "A lighthouse keeper hears a voice in the static" --rounds 5
dreamscape scenes runs/<id>
dreamscape render runs/<id>                 # --no-narration, --images placeholder
dreamscape run "..." --rounds 5             # all three steps
```

Each run is a folder under `runs/` with `story.json`, `story.md`, `rounds.json` (every round's
intents, proposals and judge scores), `scenes.json`, and the
generated images, audio and `story.mp4`, so any step can be re-run on its own.

`--offline` swaps the LLM for canned responses. The text is filler, but every stage runs,
which is useful for trying the pipeline without API keys.

### Web app

```bash
uvicorn dreamscape.api:app --reload        # http://localhost:8000
cd frontend && npm install && npm run dev  # http://localhost:5173
```

## Project layout

```
src/dreamscape/
  llm.py        provider chain (Groq, then Gemini) over OpenAI-compatible APIs; JSON parsing
  memory.py     story state, cast, world rules, arc stages, bootstrap
  agents.py     agent specs, the shared agent implementation, the coordinator
  engine.py     the round loop
  scenes.py     scene splitting and structuring (pydantic models)
  media/        images, narration, video
  pipeline.py   run folders and stage orchestration
  cli.py, api.py
tests/          runs without network or API keys
```

## Design notes

- **One agent class, five specs.** Agents differ in responsibility, model tier and output
  fields, not in code. Adding an agent is adding an `AgentSpec`.
- **Every LLM step has a fallback.** Invalid JSON gets one retry; a coordinator that names a
  non-existent agent or fails falls back to the longest proposal; scene splitting falls back
  to grouping paragraphs if the model summarises instead of splitting.
- **Model IDs are configuration.** Providers retire models (v1's Gemini 2.0 Flash and Groq Llama
  models are gone), so model names live in `.env`, not in code. Requests are spaced to the
  provider's per-minute limit, and rate-limit errors wait for the time the provider asks for.
- **Generated media degrades gracefully.** A failed image becomes a title card; a GPU that can't
  load the model is tried once, not once per scene.
- **Media is optional and isolated.** The heavy dependencies are only imported by the render
  step, so a missing package can't break story generation.

## Changes from v1

Removed: MusicGen background music, Magic Hour clip animation, the ComfyUI launcher, the
Pollinations image API (no longer free), and the unused ChromaDB store. Added: memory
bootstrap, concurrent proposals, local GPU image generation, multi-voice narration,
scene-split validation, rate-limit handling, offline mode, tests. The evaluation figures from the paper (v1) are
in `docs/paper/`.

## Tests

```bash
pytest
ruff check .
```

## Authors

Karthik Poduru, P. Manikanta Prasad. Supervised by Dr. S. Lalitha, Vel Tech University.

MIT License.
