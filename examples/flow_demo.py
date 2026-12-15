"""Original, repeatable flow: render only the authorized Ridgeline frames, then verify a separate revision."""

from __future__ import annotations

import argparse
from pathlib import Path

from repair_demo import damaged, draw, encode
from sound_demo import music, save_wav

from vibefilm.media import write_json
from vibefilm.workflow import Workflow


def fixture(folder, *, voiced=False):
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
        raise ValueError("Choose a new or empty folder")
    project = folder / "vibefilm.json"
    score = music()
    pcm = None
    tracks = [dict(id="score", label="四秒配乐草稿", wav="score.wav")]
    if voiced:
        import numpy as np

        # A new 4.8-second arrangement; the original four-second sketch stays separate.
        target = np.arange(120 * 1920) * 5 / 6
        channels = [np.interp(target, np.arange(len(score)), channel) for channel in score.T]
        pcm = np.rint(np.column_stack(channels)).astype("<i2")
        tracks.append(dict(id="mix", stream=0))
    encode(folder / "source.mkv", (damaged(n) for n in range(120)), pcm)
    save_wav(folder / "score.wav", score)
    write_json(
        project,
        dict(
            version=1,
            title="山间缆车 · Ridgeline",
            video="source.mkv",
            frame_patches="patches",
            shots=[
                dict(id="day", source="ridgeline", start=0, end=60),
                dict(id="night", source="ridgeline", source_start=60, start=60, end=120),
            ],
            profiles=dict(detail=dict(width=640, format="png")),
            tracks=tracks,
            defaults=dict(width=480, language="zh"),
            audit=dict(ignore=[dict(start=100, end=112)]),
        ),
    )
    w = Workflow(project)
    a = w.audit()
    # The answer key belongs only to the synthetic fixture. Do not auto-approve detector hits.
    ticket = dict(
        version=1,
        source=a["source"],
        audit_id=a["audit_id"],
        targets=[dict(start=19, end=20), dict(start=33, end=45), dict(start=73, end=74)],
    )
    contract = w.repair_plan(ticket)
    patches = folder / "patches"
    patches.mkdir()
    for segment in contract["segments"]:
        for n in range(segment["start"], segment["end"]):
            draw(segment["first"]["source_frame"] + n - segment["start"]).save(patches / f"{n:08d}.png")
    job = dict(
        version=1,
        name="山间缆车 · 局部返修",
        steps=[
            dict(id="scan", op="audit", report=True),
            dict(id="contact", op="review", selection=dict(frame=19, radius=3, profile="detail")),
            dict(id="music", op="sound", track="score", start=0, end=100, report=True),
            dict(id="replace", op="patch", ticket=ticket),
        ],
    )
    if voiced:
        job["steps"][2].update(track="mix", end=120)
        job["steps"][-1]["audio_track"] = "mix"
        req = dict(
            version=1,
            selection=dict(frame=19, radius=12),
            tracks=["mix"],
            question="画面中断持续了几帧？同一时间的声音是否也中断？请分开给出证据。",
        )
        job["steps"][1] = dict(id="window", op="packet", request=req)
        write_json(folder / "packet.json", req)
    write_json(folder / "repair.json", ticket)
    write_json(folder / "ridge.flow.json", job)
    return w, job


def demo(folder, *, voiced=False):
    w, job = fixture(folder, voiced=voiced)
    plan = w.flow(job)
    key = plan["plan_id"]
    paused = w.flow(job, key, steps=1)
    assert paused["status"] == "paused"
    pending = Workflow(w.project).flow(job, key)
    assert pending["status"] == "awaiting_approval"
    result = Workflow(w.project).flow(job, key, allow_patch=True, desk=True)
    if result["passed"] is not True:
        raise ValueError(result)
    write_json(folder / "result.json", result)
    return folder / result["desk"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument(
        "--voiced", action="store_true", help="build an audible source and verify its PCM after patching"
    )
    args = parser.parse_args()
    print(demo(args.folder, voiced=args.voiced))
