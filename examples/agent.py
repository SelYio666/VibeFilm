"""Small host-side example: plan a window, optionally export, or replay notes."""

import argparse
import json
from pathlib import Path

from vibefilm.workflow import Workflow


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("project", type=Path)
    ap.add_argument("--notes", type=Path)
    ap.add_argument("--export", action="store_true")
    args = ap.parse_args()
    film = Workflow(args.project)
    if args.notes:
        obj = json.loads(args.notes.read_text("utf-8-sig"))
        # Human text stays data. Only validated coordinates reach the tool.
        todo = [item["selection"] for item in film.handoff(obj)["items"]]
    else:
        todo = [{"cue": "contact", "profile": "pair"}]
    for task in todo:
        plan = film.plan(task)
        if args.export and plan["count"] <= 16 and plan["pixels"] <= 12_000_000:
            print(json.dumps(film.review(task), ensure_ascii=False))
        else:
            print(json.dumps(plan, ensure_ascii=False))


if __name__ == "__main__":
    main()
