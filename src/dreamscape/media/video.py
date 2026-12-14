"""Assemble scene images and narration into one MP4 with ffmpeg."""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

FPS = 25
SIZE = 768
SILENT_SCENE_SECONDS = 6


def find_ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        raise RuntimeError("ffmpeg not found. Install it, or: pip install imageio-ffmpeg") from None


def _run(cmd: list[str]) -> None:
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed:\n{result.stderr[-1500:]}")


def scene_clip(ffmpeg: str, image: Path, audio: Path | None, out: Path) -> Path:
    """A slow zoom over the still image, lasting as long as the narration."""
    zoom = (
        f"scale={SIZE * 2}:{SIZE * 2},"
        f"zoompan=z='min(zoom+0.0006,1.15)':d=1:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"s={SIZE}x{SIZE}:fps={FPS},format=yuv420p"
    )
    cmd = [ffmpeg, "-y", "-loop", "1", "-framerate", str(FPS), "-i", str(image)]
    if audio:
        cmd += ["-i", str(audio), "-shortest", "-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", str(SILENT_SCENE_SECONDS), "-c:a", "aac"]
    cmd += ["-vf", zoom, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", str(out)]
    _run(cmd)
    return out


def assemble(images: list[Path], audio: list[Path | None], out: Path) -> Path:
    if not images:
        raise ValueError("nothing to assemble")
    ffmpeg = find_ffmpeg()
    clips_dir = out.parent / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)

    clips = [
        scene_clip(ffmpeg, image, sound, clips_dir / f"{image.stem}.mp4")
        for image, sound in zip(images, audio, strict=True)
    ]
    listing = clips_dir / "concat.txt"
    listing.write_text("".join(f"file '{clip.resolve().as_posix()}'\n" for clip in clips), encoding="utf-8")
    _run(
        [
            ffmpeg,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(listing),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(out),
        ]
    )
    log.info("Video written to %s", out)
    return out
