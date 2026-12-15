"""Command line entry point: `dreamscape write | scenes | render | run`."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import Settings
from .llm import LLM, LLMError, ProviderChain
from .offline import OfflineLLM
from .pipeline import Run, make_scenes, render, write_story


def print_event(event: str, data: dict) -> None:
    if event == "bootstrap":
        print(f"cast: {', '.join(data['characters']) or '-'}")
    elif event == "round_start":
        print(f"\nround {data['round']} ({data['arc_stage']})")
    elif event == "intent":
        print(f"  {data['agent']:<10} {data['intent']}")
    elif event == "round_end":
        print(f"  -> kept {data['winner']}: {data['reasoning']}")
        for issue in data["issues"]:
            print(f"  ! {issue}")
        if data.get("revised"):
            remaining = data.get("remaining_issues") or []
            print(f"  ~ revised once; {len(remaining)} issue(s) remain")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dreamscape", description="Multi-agent story generation.")
    parser.add_argument("--offline", action="store_true", help="use canned responses instead of an LLM API")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    write = sub.add_parser("write", help="write a story")
    write.add_argument("prompt")
    write.add_argument("--rounds", type=int, default=5)

    scenes = sub.add_parser("scenes", help="split a written story into structured scenes")
    scenes.add_argument("run_dir", type=Path)

    rend = sub.add_parser("render", help="images, narration and video for a run with scenes")
    rend.add_argument("run_dir", type=Path)
    rend.add_argument("--no-narration", action="store_true")
    rend.add_argument("--images", choices=("auto", "local", "placeholder"), help="image generator (default: auto)")

    run = sub.add_parser("run", help="write, split and render in one go")
    run.add_argument("prompt")
    run.add_argument("--rounds", type=int, default=5)
    run.add_argument("--no-narration", action="store_true")
    run.add_argument("--images", choices=("auto", "local", "placeholder"), help="image generator (default: auto)")
    return parser


def make_llm(offline: bool, settings: Settings) -> LLM:
    return OfflineLLM() if offline else ProviderChain.from_settings(settings)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    settings = Settings.from_env()

    try:
        llm = make_llm(args.offline, settings)
        if args.command in ("write", "run"):
            run = write_story(llm, args.prompt, args.rounds, settings.output_dir, on_event=print_event)
            print(f"\nstory saved to {run.story_file}")
        else:
            run = Run(args.run_dir)

        if args.command in ("scenes", "run"):
            scenes = make_scenes(llm, run)
            print(f"{len(scenes)} scenes saved to {run.scenes_file}")

        if args.command in ("render", "run"):
            images = "placeholder" if args.offline else (args.images or settings.image_backend)
            video = render(run, settings.models_dir, narrate=not args.no_narration, image_backend=images)
            print(f"video saved to {video}")
    except (LLMError, RuntimeError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
