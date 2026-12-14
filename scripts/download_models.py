"""Download the Kokoro TTS model files (~340 MB) into ./models."""

from __future__ import annotations

import sys
import urllib.request
from pathlib import Path

RELEASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
FILES = ("kokoro-v1.0.onnx", "voices-v1.0.bin")


def download(url: str, target: Path) -> None:
    last_shown = -1

    def progress(blocks: int, block_size: int, total: int) -> None:
        nonlocal last_shown
        if total <= 0:
            return
        percent = min(100, blocks * block_size * 100 // total)
        if percent // 10 > last_shown // 10:  # report every 10%
            last_shown = percent
            print(f"  {target.name}: {percent}%", flush=True)

    partial = target.with_suffix(target.suffix + ".part")
    urllib.request.urlretrieve(url, partial, reporthook=progress)
    partial.rename(target)


def main() -> int:
    models = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("models")
    models.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        target = models / name
        if target.exists():
            print(f"  {name}: already present")
            continue
        download(f"{RELEASE}/{name}", target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
