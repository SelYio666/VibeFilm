"""Generate a minimal built-in pillow-slate project ready for bare standalone vibefilm CLI commands.

Unlike host-registered adapters such as pillow-ridgeline, pillow-slate is built into the core
package so a fresh CLI process can run render-plan / render / render-status out of the box without
any dynamic script loading.
"""

from __future__ import annotations

import argparse
import json
from fractions import Fraction
from pathlib import Path

import av
from PIL import Image

from vibefilm.media import write_json
from vibefilm.workflow import Workflow


def make_slate_project(folder: Path) -> dict:
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
        raise ValueError("Choose a new or empty folder")

    mkv = folder / "slate.mkv"
    with mkv.open("xb") as out, av.open(out, mode="w", format="matroska") as mux:
        stream = mux.add_stream("ffv1", rate=25)
        stream.width = 320
        stream.height = 180
        stream.pix_fmt = "bgr0"
        for n in range(40):
            # Deliberate single black frame at #8 (shot_a) and flash at #28 (shot_b).
            if n == 8:
                color = (0, 0, 0)
            elif n == 28:
                color = (255, 255, 255)
            else:
                color = (28 + (n % 20) * 3, 56, 86)
            vf = av.VideoFrame.from_image(Image.new("RGB", (320, 180), color))
            vf.time_base = Fraction(1, 25)
            vf.pts = n
            mux.mux(stream.encode(vf))
        mux.mux(stream.encode())

    (folder / "shot_a.txt").write_text("day-slate-v1\n", encoding="utf8")
    (folder / "shot_b.txt").write_text("night-slate-v1\n", encoding="utf8")

    project = folder / "vibefilm.json"
    write_json(
        project,
        dict(
            version=1,
            title="内置板卡 · Built-in Slate",
            video="slate.mkv",
            shots=[
                dict(id="shot_a", source="slate", start=0, end=20),
                dict(id="shot_b", source="slate", source_start=20, start=20, end=40),
            ],
            render=dict(
                shots=dict(
                    shot_a=dict(
                        adapter="pillow-slate",
                        params=dict(background="#203044", accent="#c7ee93", marker="#ff7b54"),
                        dependencies=["shot_a.txt"],
                    ),
                    shot_b=dict(
                        adapter="pillow-slate",
                        params=dict(background="#142235", accent="#a9d5ff", marker="#ffd166"),
                        dependencies=["shot_b.txt"],
                    ),
                )
            ),
        ),
    )
    w = Workflow(project)
    a = w.audit()
    ticket = dict(
        version=1,
        source=a["source"],
        audit_id=a["audit_id"],
        targets=[dict(start=8, end=9), dict(start=28, end=29)],
    )
    write_json(folder / "render.request.json", dict(version=1, ticket=ticket))
    plan = w.render_plan(ticket)
    return dict(
        project=str(project),
        request=str(folder / "render.request.json"),
        plan_id=plan["plan_id"],
        next_commands=[
            f"vibefilm -p {project.as_posix()} renderers",
            f"vibefilm -p {project.as_posix()} render-plan {(folder / 'render.request.json').as_posix()}",
            f"vibefilm -p {project.as_posix()} render {(folder / 'render.request.json').as_posix()} --execute {plan['plan_id']} --allow-render",
            f"vibefilm -p {project.as_posix()} render-status {plan['plan_id']}",
        ],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    print(json.dumps(make_slate_project(parser.parse_args().folder), ensure_ascii=False, indent=2))
