"""End-to-end Ridgeline incremental render & two-phase voiced delivery acceptance demo.

Starts from a fresh directory with NO target PNGs:
  Run 1 (cold):   render plan -> local render approval -> redraws 14 frames -> independent patch approval -> verified FFV1 + PCM16 revision.
  Run 2 (warm):   identical inputs -> 14 cache hits, 0 frames redrawn.
  Run 3 (night):  modify ONLY the night shot's declared render param -> 13 cache hits, 1 frame (#73) redrawn -> independent patch & verification.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
from repair_demo import damaged, encode
from ridgeline_renderer import DEFAULT_DAY, DEFAULT_NIGHT, ridgeline_registry
from sound_demo import music, save_wav

from vibefilm.media import read_json, write_json
from vibefilm.workflow import Workflow


def fixture(folder: Path, *, call_log: list[dict] | None = None):
    """Build a clean Ridgeline voiced project with NO pre-generated target PNGs."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
        raise ValueError("Choose a new or empty folder")

    score = music()
    # 4.8-second stereo PCM16 mix (230,400 samples/ch @ 48 kHz) aligned to 120 frames @ 25 fps.
    target = np.arange(120 * 1920) * 5 / 6
    channels = [np.interp(target, np.arange(len(score)), channel) for channel in score.T]
    pcm = np.rint(np.column_stack(channels)).astype("<i2")

    encode(folder / "source.mkv", (damaged(n) for n in range(120)), pcm)
    save_wav(folder / "score.wav", score)

    scenes = folder / "scenes"
    scenes.mkdir()
    write_json(scenes / "day_look.json", dict(DEFAULT_DAY))
    write_json(scenes / "night_look.json", dict(DEFAULT_NIGHT))

    project = folder / "vibefilm.json"
    write_json(
        project,
        dict(
            version=1,
            title="山间缆车 · Ridgeline v0.7",
            video="source.mkv",
            shots=[
                dict(id="day", source="ridgeline", start=0, end=60),
                dict(id="night", source="ridgeline", source_start=60, start=60, end=120),
            ],
            render=dict(
                shots=dict(
                    day=dict(
                        adapter="pillow-ridgeline",
                        scene="ridgeline-day",
                        params=dict(mood="day"),
                        dependencies=["scenes/day_look.json"],
                        dependencies_complete=True,
                        output_context=dict(color_space="sRGB", delivery="intermediate"),
                    ),
                    night=dict(
                        adapter="pillow-ridgeline",
                        scene="ridgeline-night",
                        params=dict(mood="night", star_count=48, moon_shift_x=0),
                        dependencies=["scenes/night_look.json"],
                        dependencies_complete=True,
                        output_context=dict(color_space="sRGB", delivery="intermediate"),
                    ),
                )
            ),
            profiles=dict(detail=dict(width=640, format="png")),
            tracks=[
                dict(id="score", label="四秒配乐草稿", wav="score.wav"),
                dict(id="mix", label="片内完整混音", stream=0),
            ],
            defaults=dict(width=480, language="zh"),
            audit=dict(ignore=[dict(start=100, end=112)]),
        ),
    )

    reg = ridgeline_registry(call_log=call_log)
    w = Workflow(project, renderers=reg)
    a = w.audit()
    # Known synthetic fixture ground-truth targets; never auto-approve real detector hits.
    ticket = dict(
        version=1,
        source=a["source"],
        audit_id=a["audit_id"],
        targets=[dict(start=19, end=20), dict(start=33, end=45), dict(start=73, end=74)],
    )
    write_json(folder / "repair.json", ticket)
    render_req = dict(version=1, ticket=ticket)
    write_json(folder / "render.request.json", render_req)
    packet_req = dict(
        version=1,
        selection=dict(frame=19, radius=12),
        tracks=["mix"],
        question="画面中断持续了几帧？同一时间的声音是否也中断？请分开给出证据。",
    )
    write_json(folder / "packet.json", packet_req)
    phase1_flow = dict(
        version=1,
        name="山间缆车 · 阶段一增量渲染",
        steps=[
            dict(id="scan", op="audit", report=True),
            dict(id="window", op="packet", request=packet_req),
            dict(id="music", op="sound", track="mix", start=0, end=120, report=True),
            dict(id="redraw", op="render", ticket=ticket),
        ],
    )
    write_json(folder / "phase1.render.flow.json", phase1_flow)
    return w, ticket, phase1_flow


def demo(folder: Path):
    """Run all three Ridgeline acceptance passes (14 -> 0 -> 1) and verify voiced FFV1 revisions."""
    call_log: list[dict] = []
    w, ticket, phase1 = fixture(folder, call_log=call_log)
    assert not (folder / "patches").exists()

    # --- Pass 1: Cold cache (expect 14 actual draws) ---
    call_log.clear()
    plan1 = w.flow(phase1)
    assert plan1["status"] == "planned"
    assert plan1["steps"][-1]["cache_hits"] == 0 and plan1["steps"][-1]["to_render"] == 14
    assert len(call_log) == 0

    wait_render = w.flow(phase1, plan1["plan_id"])
    assert wait_render["status"] == "awaiting_render_approval"
    assert len(call_log) == 0

    # Explicit local test-fixture render approval (separate from patch approval).
    done_render1 = w.flow(phase1, plan1["plan_id"], allow_render=True, desk=True)
    assert done_render1["status"] == "completed"
    r1_facts = done_render1["steps"][-1]["facts"]
    r1_set = r1_facts["artifact_set_id"]
    pass1_calls = [c["frame"] for c in call_log]
    assert len(pass1_calls) == 14
    assert r1_facts["summary"]["rendered_frames"] == 14
    assert r1_facts["summary"]["cache_hits"] == 0
    assert r1_facts["summary"]["rendered_frame_numbers"] == pass1_calls

    # Phase 2: Independent patch preflight & separate local patch approval.
    phase2_pass1 = dict(
        version=1,
        name="山间缆车 · 阶段二有声合成验收（首轮）",
        steps=[dict(id="assemble", op="patch", ticket=ticket, render_set=r1_set, audio_track="mix")],
    )
    write_json(folder / "phase2.patch.flow.json", phase2_pass1)
    p2_plan1 = w.flow(phase2_pass1)
    p2_wait1 = w.flow(phase2_pass1, p2_plan1["plan_id"], allow_render=True)
    assert p2_wait1["status"] == "awaiting_approval"
    p2_done1 = w.flow(phase2_pass1, p2_plan1["plan_id"], allow_patch=True, desk=True)
    assert p2_done1["passed"] is True
    a1 = p2_done1["steps"][0]["facts"]["audio"]
    assert a1["passed"] is True and a1["rate"] == 48000 and a1["channels"] == 2
    assert a1["checked_samples"] == 230400 and a1["pcm_sha256"] == a1["decoded_sha256"]

    # --- Pass 2: Warm cache, identical inputs (expect 0 actual draws) ---
    call_log.clear()
    rplan2 = w.render_plan(ticket)
    assert rplan2["budget"]["cache_hit_frames"] == 14 and rplan2["budget"]["render_frames"] == 0
    r2_receipt = w.render_run(ticket, rplan2["plan_id"], allow_render=True)
    pass2_calls = [c["frame"] for c in call_log]
    assert pass2_calls == []
    assert r2_receipt["summary"]["rendered_frames"] == 0
    assert r2_receipt["summary"]["cache_hits"] == 14
    assert r2_receipt["artifact_set_id"] == r1_set

    # --- Pass 3: Modify ONLY night shot declared render params (expect 1 actual draw: #73) ---
    cfg = read_json(w.project)
    cfg["render"]["shots"]["night"]["params"]["sky"] = "#0d2747"
    cfg["render"]["shots"]["night"]["params"]["star_count"] = 84
    cfg["render"]["shots"]["night"]["params"]["moon_shift_x"] = 10
    write_json(w.project, cfg)

    call_log.clear()
    rplan3 = w.render_plan(ticket)
    assert rplan3["plan_id"] != rplan2["plan_id"]
    assert rplan3["budget"]["cache_hit_frames"] == 13 and rplan3["budget"]["render_frames"] == 1
    r3_receipt = w.render_run(ticket, rplan3["plan_id"], allow_render=True)
    pass3_calls = [c["frame"] for c in call_log]
    assert pass3_calls == [73]
    assert r3_receipt["summary"]["rendered_frames"] == 1
    assert r3_receipt["summary"]["cache_hits"] == 13
    assert r3_receipt["summary"]["rendered_frame_numbers"] == [73]
    r3_set = r3_receipt["artifact_set_id"]
    assert r3_set != r1_set

    phase2_pass3 = dict(
        version=1,
        name="山间缆车 · 阶段二有声合成验收（夜景调参）",
        steps=[dict(id="assemble", op="patch", ticket=ticket, render_set=r3_set, audio_track="mix")],
    )
    write_json(folder / "phase2.night.patch.flow.json", phase2_pass3)
    p2_plan3 = w.flow(phase2_pass3)
    p2_done3 = w.flow(phase2_pass3, p2_plan3["plan_id"], allow_patch=True, desk=True)
    assert p2_done3["passed"] is True
    a3 = p2_done3["steps"][0]["facts"]["audio"]
    assert a3["passed"] is True and a3["checked_samples"] == 230400
    assert a3["decoded_sha256"] == a1["decoded_sha256"]

    report = dict(
        version=1,
        project="vibefilm.json",
        pass1_cold=dict(
            render_plan_id=done_render1["steps"][-1]["render_plan_id"],
            artifact_set_id=r1_set,
            actual_draw_calls=pass1_calls,
            rendered_frames=r1_facts["summary"]["rendered_frames"],
            cache_hits=r1_facts["summary"]["cache_hits"],
            phase1_desk=done_render1["desk"],
            phase2_plan_id=p2_plan1["plan_id"],
            phase2_desk=p2_done1["desk"],
            revision=p2_done1["steps"][0]["artifacts"]["revision.mkv"],
            protected_frames=p2_done1["steps"][0]["facts"]["protected_frames"],
            unexpected_count=p2_done1["steps"][0]["facts"]["unexpected_count"],
            audio=a1,
        ),
        pass2_warm=dict(
            render_plan_id=rplan2["plan_id"],
            artifact_set_id=r2_receipt["artifact_set_id"],
            actual_draw_calls=pass2_calls,
            rendered_frames=r2_receipt["summary"]["rendered_frames"],
            cache_hits=r2_receipt["summary"]["cache_hits"],
            receipt=r2_receipt["artifacts"]["receipt.json"],
        ),
        pass3_night_param=dict(
            render_plan_id=rplan3["plan_id"],
            artifact_set_id=r3_set,
            actual_draw_calls=pass3_calls,
            rendered_frames=r3_receipt["summary"]["rendered_frames"],
            cache_hits=r3_receipt["summary"]["cache_hits"],
            receipt=r3_receipt["artifacts"]["receipt.json"],
            phase2_plan_id=p2_plan3["plan_id"],
            phase2_desk=p2_done3["desk"],
            revision=p2_done3["steps"][0]["artifacts"]["revision.mkv"],
            protected_frames=p2_done3["steps"][0]["facts"]["protected_frames"],
            unexpected_count=p2_done3["steps"][0]["facts"]["unexpected_count"],
            audio=a3,
        ),
    )
    write_json(folder / "acceptance_report.json", report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    out = demo(parser.parse_args().folder)
    print(json.dumps(out, ensure_ascii=False, indent=2))
