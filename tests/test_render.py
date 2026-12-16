"""Comprehensive v0.7.0 tests: renderer adapters, incremental cache, two-phase handoff & negative cases."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from PIL import Image
from render_demo import demo as run_ridgeline_demo
from render_demo import fixture as ridgeline_fixture
from repair_demo import draw as legacy_draw
from ridgeline_renderer import ridgeline_adapter, ridgeline_registry

from vibefilm import patch, render
from vibefilm.media import read_json, write_json
from vibefilm.renderers import PillowAdapter, default_registry
from vibefilm.spec import Flow, Project, ShotRender
from vibefilm.workflow import Workflow


def _schema(name: str) -> Draft202012Validator:
    doc = read_json(Path(__file__).resolve().parents[1] / "schemas" / f"{name}.schema.json")
    Draft202012Validator.check_schema(doc)
    return Draft202012Validator(doc)


def test_ridgeline_incremental_14_0_1_and_voiced_patch(tmp_path):
    """Primary v0.7.0 acceptance: 14 cold -> 0 warm -> 1 night-only, with 106 protected & PCM16 verified."""
    report = run_ridgeline_demo(tmp_path)
    assert not (tmp_path / "patches").exists()

    p1 = report["pass1_cold"]
    assert len(p1["actual_draw_calls"]) == 14
    assert p1["actual_draw_calls"] == [19, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 73]
    assert p1["rendered_frames"] == 14 and p1["cache_hits"] == 0
    assert p1["protected_frames"] == 106 and p1["unexpected_count"] == 0
    assert p1["audio"]["passed"] is True
    assert p1["audio"]["track"] == "mix"
    assert p1["audio"]["rate"] == 48000 and p1["audio"]["channels"] == 2
    assert p1["audio"]["checked_samples"] == 230400
    assert p1["audio"]["pcm_sha256"] == p1["audio"]["decoded_sha256"]

    p2 = report["pass2_warm"]
    assert p2["actual_draw_calls"] == []
    assert p2["rendered_frames"] == 0 and p2["cache_hits"] == 14
    assert p2["artifact_set_id"] == p1["artifact_set_id"]

    p3 = report["pass3_night_param"]
    assert p3["actual_draw_calls"] == [73]
    assert p3["rendered_frames"] == 1 and p3["cache_hits"] == 13
    assert p3["artifact_set_id"] != p1["artifact_set_id"]
    assert p3["protected_frames"] == 106 and p3["unexpected_count"] == 0
    assert p3["audio"]["passed"] is True
    assert p3["audio"]["checked_samples"] == 230400
    assert p3["audio"]["decoded_sha256"] == p1["audio"]["decoded_sha256"]

    # Both Phase-1 and Phase-2 offline desks should be valid self-contained HTML snapshots.
    for rel in (p1["phase1_desk"], p1["phase2_desk"], p3["phase2_desk"]):
        html = (tmp_path / rel).read_text("utf8")
        assert "@@DATA@@" not in html and "default-src 'none'" in html
        payload = json.loads(html.split('id="payload">', 1)[1].split("</script>", 1)[0])
        assert len(payload["projectShots"]) == 2
        assert payload["linkedRender"] is not None
        assert payload["nextSafeAction"]
    p1_html = (tmp_path / p1["phase1_desk"]).read_text("utf8")
    p1_payload = json.loads(p1_html.split('id="payload">', 1)[1].split("</script>", 1)[0])
    assert [c["frame"] for c in p1_payload["cards"][-1]] == [19, 38, 73]
    assert all(c["b"] in p1_payload["images"] for c in p1_payload["cards"][-1])


def test_shot_dependency_file_invalidation_only_redraws_affected_shot(tmp_path):
    """Changing scenes/night_look.json invalidates ONLY night #73; all 13 day frames hit cache."""
    calls: list[dict] = []
    w, ticket, _ = ridgeline_fixture(tmp_path, call_log=calls)
    p1 = w.render_plan(ticket)
    w.render_run(ticket, p1["plan_id"], allow_render=True)
    assert len(calls) == 14

    calls.clear()
    look = read_json(tmp_path / "scenes/night_look.json")
    look["sky"] = "#0b223d"
    write_json(tmp_path / "scenes/night_look.json", look)

    p2 = w.render_plan(ticket)
    assert p2["plan_id"] != p1["plan_id"]
    assert p2["budget"]["cache_hit_frames"] == 13 and p2["budget"]["render_frames"] == 1
    with pytest.raises(ValueError, match="plan changed"):
        w.render_run(ticket, p1["plan_id"], allow_render=True)
    r2 = w.render_run(ticket, p2["plan_id"], allow_render=True)
    assert [c["frame"] for c in calls] == [73]
    assert r2["summary"]["cache_hits"] == 13 and r2["summary"]["rendered_frames"] == 1


def test_external_manifest_reserved_adapters_and_validated_ingest(tmp_path):
    """External manifest handoff works for external-manifest/blender/remotion; reserved never execs locally."""
    w, ticket, _ = ridgeline_fixture(tmp_path)
    adapters = {a["id"]: a for a in w.renderers()}
    assert adapters["pillow-slate"]["status"] == "implemented"
    assert adapters["external-manifest"]["status"] == "implemented"
    assert adapters["blender"]["status"] == "interface_reserved"
    assert adapters["blender"]["capabilities"]["supports_local_execution"] is False
    assert adapters["remotion"]["status"] == "interface_reserved"
    assert adapters["remotion"]["capabilities"]["supports_local_execution"] is False

    # Configure day -> blender (reserved), night -> remotion (reserved).
    cfg = read_json(w.project)
    cfg["render"]["shots"]["day"] = dict(
        adapter="blender",
        scene="ridgeline-day.blend",
        params=dict(scene_name="DayScene", engine="CYCLES", samples=32),
        dependencies=["scenes/day_look.json"],
    )
    cfg["render"]["shots"]["night"] = dict(
        adapter="remotion",
        scene="RidgelineNight",
        params=dict(composition="NightComp", scale=1.0),
        dependencies=["scenes/night_look.json"],
    )
    write_json(w.project, cfg)

    plan = w.render_plan(ticket)
    assert not plan["can_execute"] and plan["can_export_manifest"]
    assert {b["code"] for b in plan["blockers"]} == {"reserved_adapter"}
    with pytest.raises(ValueError, match="blocked"):
        w.render_run(ticket, plan["plan_id"], allow_render=True)

    exported = w.render_manifest(ticket)
    assert exported["execution"] == "external_handoff_only"
    _schema("rendermanifest").validate(exported["manifest"])
    _schema("renderrequest").validate(dict(version=1, ticket=ticket))
    assert (tmp_path / exported["artifacts"]["render_manifest.json"]).is_file()

    # Empty ingest directory rejected cleanly.
    inbox = tmp_path / "external_out"
    inbox.mkdir()
    with pytest.raises(ValueError, match="allow-render"):
        w.render_ingest(ticket, plan["plan_id"], "external_out", allow_render=False)
    with pytest.raises(ValueError, match="Missing rendered PNG"):
        w.render_ingest(ticket, plan["plan_id"], "external_out", allow_render=True)

    # Render exact 14 target PNGs externally into external_out.
    target_frames = [t["frame"] for t in exported["manifest"]["tasks"]]
    for n in target_frames:
        legacy_draw(n).save(inbox / f"{n:08d}.png")

    # Extra unauthorized frame rejected.
    legacy_draw(20).save(inbox / "00000020.png")
    with pytest.raises(ValueError, match="Unauthorized or unexpected"):
        w.render_ingest(ticket, plan["plan_id"], "external_out", allow_render=True)
    (inbox / "00000020.png").unlink()

    # Wrong mode / wrong size rejected.
    Image.new("RGBA", (640, 360), (0, 0, 0, 255)).save(inbox / "00000019.png")
    with pytest.raises(ValueError, match="RGB PNG"):
        w.render_ingest(ticket, plan["plan_id"], "external_out", allow_render=True)
    Image.new("RGB", (32, 32), "blue").save(inbox / "00000019.png")
    with pytest.raises(ValueError, match="RGB PNG"):
        w.render_ingest(ticket, plan["plan_id"], "external_out", allow_render=True)
    legacy_draw(19).save(inbox / "00000019.png")

    # Path traversal / .vibefilm rejected.
    for bad_dir in ("../outside", ".vibefilm", "C:/invalid", ".", "external_out\\sub"):
        with pytest.raises(ValueError):
            w.render_ingest(ticket, plan["plan_id"], bad_dir, allow_render=True)

    # Valid ingest publishes immutable artifact_set_id and passes Phase 2 voiced patch!
    receipt = w.render_ingest(ticket, plan["plan_id"], "external_out", allow_render=True)
    assert receipt["mode"] == "external_ingest"
    assert receipt["summary"]["ingested_frames"] == 14
    rset = receipt["artifact_set_id"]

    patch_flow = dict(
        version=1,
        name="外部回收校验后合成",
        steps=[dict(id="p", op="patch", ticket=ticket, render_set=rset, audio_track="mix")],
    )
    pplan = w.flow(patch_flow)
    done = w.flow(patch_flow, pplan["plan_id"], allow_patch=True)
    assert done["passed"] is True
    assert done["steps"][0]["facts"]["audio"]["checked_samples"] == 230400


def test_cross_shot_unmapped_gap_and_fractional_source_blocked(tmp_path):
    """Cross-shot splits cleanly; unmapped timeline gaps and unsupported fractional sources are blocked."""
    calls: list[dict] = []
    w, _, _ = ridgeline_fixture(tmp_path, call_log=calls)
    a = w.audit()
    # Cross-shot target [58, 62) spans day [58,60) and night [60,62).
    cross_ticket = dict(
        version=1,
        source=a["source"],
        audit_id=a["audit_id"],
        targets=[dict(start=58, end=62)],
    )
    plan = w.render_plan(cross_ticket)
    assert plan["can_execute"] and len(plan["shots"]) == 2
    assert [(s["shot_id"], s["frames"]) for s in plan["shots"]] == [
        ("day", [58, 59]),
        ("night", [60, 61]),
    ]

    # Introduce an unmapped gap [20, 30) and a fractional-speed shot [30, 40) with step_den=2.
    cfg = read_json(w.project)
    cfg["shots"] = [
        dict(id="day", source="ridgeline", start=0, end=20),
        dict(id="slow", source="ridgeline", start=30, end=40, source_start=30, step_num=1, step_den=2),
        dict(id="night", source="ridgeline", start=60, end=120, source_start=60),
    ]
    cfg["render"]["shots"]["slow"] = dict(adapter="pillow-ridgeline", params=dict(mood="day"))
    write_json(w.project, cfg)
    w2 = Workflow(w.project, renderers=ridgeline_registry(call_log=calls))
    a2 = w2.audit()

    # Old ticket rejected as stale.
    with pytest.raises(ValueError, match="Stale repair"):
        w2.render_plan(cross_ticket)

    # Gap frame #25 blocked.
    gap_ticket = dict(
        version=1, source=a2["source"], audit_id=a2["audit_id"], targets=[dict(start=25, end=26)]
    )
    gp = w2.render_plan(gap_ticket)
    assert not gp["can_execute"] and not gp["can_export_manifest"]
    assert any(b["code"] == "unmapped_frame" and b["frame"] == 25 for b in gp["blockers"])
    with pytest.raises(ValueError, match="blocked"):
        w2.render_run(gap_ticket, gp["plan_id"], allow_render=True)

    # Fractional source position on frame #31 (source_q = 61/2) blocked cleanly without guessing.
    frac_ticket = dict(
        version=1, source=a2["source"], audit_id=a2["audit_id"], targets=[dict(start=30, end=32)]
    )
    fp = w2.render_plan(frac_ticket)
    assert not fp["can_execute"] and not fp["can_export_manifest"]
    assert any(b["code"] == "fractional_source_frame" and b["frame"] == 31 for b in fp["blockers"])
    with pytest.raises(ValueError, match="blocked"):
        w2.render_run(frac_ticket, fp["plan_id"], allow_render=True)
    assert len(calls) == 0


def test_corrupt_cache_detection_quarantine_and_recovery(tmp_path):
    """Damaged cached PNG or meta.json is always detected, blocks unsafe reuse, and rebuilds cleanly with --repair-cache."""
    calls: list[dict] = []
    w, ticket, _ = ridgeline_fixture(tmp_path, call_log=calls)
    p1 = w.render_plan(ticket)
    w.render_run(ticket, p1["plan_id"], allow_render=True)
    assert len(calls) == 14

    # Corrupt ONLY cached frame #73's PNG bytes on disk.
    key73 = next(t["cache_key"] for t in p1["tasks"] if t["frame"] == 73)
    png73 = w.workspace / "render_cache" / key73[:2] / key73 / "frame.png"
    raw = bytearray(png73.read_bytes())
    raw[-12] ^= 0xFF
    png73.write_bytes(bytes(raw))

    # Read-only plan detects corruption WITHOUT deleting or rewriting cache.
    calls.clear()
    bad_plan = w.render_plan(ticket)
    assert not bad_plan["can_execute"]
    assert bad_plan["budget"]["corrupt_cache_frames"] == 1
    assert bad_plan["budget"]["cache_hit_frames"] == 13
    assert [c["frame"] for c in bad_plan["corrupt_frames"]] == [73]
    assert any(b["code"] == "corrupt_cache" for b in bad_plan["blockers"])

    # Cannot execute without repair_cache=True, and cannot reuse non-repair plan_id with repair_cache=True.
    with pytest.raises(ValueError, match="blocked"):
        w.render_run(ticket, bad_plan["plan_id"], allow_render=True)
    with pytest.raises(ValueError, match="plan changed"):
        w.render_run(ticket, bad_plan["plan_id"], allow_render=True, repair_cache=True)

    # Plan & execute with explicit repair_cache=True -> quarantines bad #73, redraws ONLY #73!
    fix_plan = w.render_plan(ticket, repair_cache=True)
    assert fix_plan["can_execute"] and fix_plan["plan_id"] != bad_plan["plan_id"]
    rec = w.render_run(ticket, fix_plan["plan_id"], allow_render=True, repair_cache=True)
    assert [c["frame"] for c in calls] == [73]
    assert rec["summary"]["cache_hits"] == 13
    assert rec["summary"]["rendered_frames"] == 1
    assert rec["summary"]["corrupt_recovered"] == 1
    assert rec["summary"]["recovered_corrupt_frames"] == [73]
    assert list((w.workspace / "render_cache" / ".quarantine").iterdir())

    # Subsequent warm run hits all 14 again with 0 redraws.
    calls.clear()
    p_clean = w.render_plan(ticket)
    assert p_clean["can_execute"] and p_clean["budget"]["cache_hit_frames"] == 14
    r_clean = w.render_run(ticket, p_clean["plan_id"], allow_render=True)
    assert calls == [] and r_clean["summary"]["rendered_frames"] == 0


def test_incomplete_dependencies_safe_fallback(tmp_path):
    """When dependencies_complete=False, frames safely bypass cache and redraw every run."""
    calls: list[dict] = []
    w, ticket, _ = ridgeline_fixture(tmp_path, call_log=calls)
    cfg = read_json(w.project)
    cfg["render"]["shots"]["night"]["dependencies_complete"] = False
    write_json(w.project, cfg)

    p1 = w.render_plan(ticket)
    assert p1["budget"]["bypass_cache_frames"] == 1
    t73 = next(t for t in p1["tasks"] if t["frame"] == 73)
    assert (
        not t73["cacheable"] and t73["cache_key"] is None and t73["cache_status"] == "bypass_uncacheable"
    )

    w.render_run(ticket, p1["plan_id"], allow_render=True)
    assert len(calls) == 14

    calls.clear()
    r2 = w.render_run(ticket, p1["plan_id"], allow_render=True)
    # 13 day frames hit cache; night #73 safely bypasses cache and redraws!
    assert [c["frame"] for c in calls] == [73]
    assert r2["summary"]["cache_hits"] == 13 and r2["summary"]["rendered_frames"] == 1
    assert r2["summary"]["bypass_cache_frames"] == 1


def test_mid_render_failure_recovery_and_concurrency_lock(tmp_path):
    """Crash mid-render preserves completed frames in cache; requires --retry; rejects concurrent writer."""
    calls: list[int] = []
    should_fail = {"on_frame": 36}
    base_adapter = ridgeline_adapter()

    def flaky_draw(req):
        if req.frame == should_fail["on_frame"]:
            raise RuntimeError("simulated renderer crash on frame 36")
        calls.append(req.frame)
        return base_adapter.render_frame(req)

    reg = default_registry()
    reg.register(
        PillowAdapter(
            id="pillow-ridgeline",
            version="1.0.0",
            draw=flaky_draw,
            param_model=base_adapter.param_model,
            sources=("ridgeline",),
        )
    )
    w0, ticket, _ = ridgeline_fixture(tmp_path)
    w = Workflow(w0.project, renderers=reg)
    plan = w.render_plan(ticket)
    pid = plan["plan_id"]

    with pytest.raises(RuntimeError, match="simulated renderer crash"):
        w.render_run(ticket, pid, allow_render=True)

    # First 4 frames (#19, #33, #34, #35) were drawn & atomically cached; no artifact set published.
    assert calls == [19, 33, 34, 35]
    st = w.render_status(pid)
    assert st["status"] == "failed" and st["state"]["failed_frame"] == 36
    assert st["artifact_set_id"] is None

    # Retrying without retry=True is blocked.
    with pytest.raises(ValueError, match="retry"):
        w.render_run(ticket, pid, allow_render=True)

    # Concurrent writer lock blocks overlapping execution.
    lock_file = w.workspace / "renders" / "runs" / pid / "run.lock"
    with render.exclusive_lock(lock_file):
        with pytest.raises(ValueError, match="active writer"):
            w.render_run(ticket, pid, allow_render=True, retry=True)

    # Fix failure and retry: first 4 hit cache, ONLY remaining 10 frames are drawn!
    should_fail["on_frame"] = -1
    calls.clear()
    rec = w.render_run(ticket, pid, allow_render=True, retry=True)
    assert calls == [36, 37, 38, 39, 40, 41, 42, 43, 44, 73]
    assert rec["summary"]["cache_hits"] == 4 and rec["summary"]["rendered_frames"] == 10
    assert w.render_status(pid)["status"] == "completed"


def test_dependency_drift_during_render_and_tampered_render_set(tmp_path):
    """Dependency mutation mid-render aborts without publishing; tampered render_set is rejected by patch."""
    base_adapter = ridgeline_adapter()
    mutate = {"active": True}

    def mutating_draw(req):
        im = base_adapter.render_frame(req)
        if mutate["active"] and req.frame == 19:
            look_path = tmp_path / "scenes/night_look.json"
            look_path.write_text(json.dumps(dict(sky="#001122")), encoding="utf8")
        return im

    reg = default_registry()
    reg.register(
        PillowAdapter(
            id="pillow-ridgeline",
            version="1.0.0",
            draw=mutating_draw,
            param_model=base_adapter.param_model,
            sources=("ridgeline",),
        )
    )
    w0, ticket, _ = ridgeline_fixture(tmp_path)
    w = Workflow(w0.project, renderers=reg)
    plan = w.render_plan(ticket)
    with pytest.raises(ValueError, match="dependency changed during execution"):
        w.render_run(ticket, plan["plan_id"], allow_render=True)
    assert not list((w.workspace / "renders" / "sets").glob("*"))

    # Now run cleanly, then tamper with render_set PNG and verify patch rejects it.
    mutate["active"] = False
    p2 = w.render_plan(ticket)
    rec = w.render_run(ticket, p2["plan_id"], allow_render=True)
    rset = rec["artifact_set_id"]
    set_dir = w.workspace / "renders" / "sets" / rset

    # Extra unauthorized PNG injected into render_set -> rejected!
    Image.new("RGB", (640, 360), "green").save(set_dir / "00000020.png")
    patch_job = dict(
        version=1,
        steps=[dict(id="p", op="patch", ticket=ticket, render_set=rset, audio_track="mix")],
    )
    with pytest.raises(ValueError, match="unexpected or missing files"):
        w.flow(patch_job)
    (set_dir / "00000020.png").unlink()

    # Tampered PNG inside render_set -> rejected!
    f19 = set_dir / "00000019.png"
    orig19 = f19.read_bytes()
    Image.new("RGB", (640, 360), "red").save(f19)
    with pytest.raises(ValueError, match="tampered or corrupted"):
        w.flow(patch_job)
    f19.write_bytes(orig19)


def test_authorization_isolation_audio_errors_and_security_guards(tmp_path, monkeypatch):
    """Verify two-phase isolation, no MCP execution, short audio / 1-sample flip rejection, and schema safety."""
    calls: list[dict] = []
    w, ticket, phase1 = ridgeline_fixture(tmp_path, call_log=calls)

    # Cannot mix render and patch in one Flow.
    with pytest.raises(ValueError, match="last step"):
        Flow.model_validate(
            dict(
                version=1,
                steps=[
                    dict(id="r", op="render", ticket=ticket),
                    dict(id="p", op="patch", ticket=ticket, audio_track="mix"),
                ],
            )
        )

    # allow_patch=True CANNOT authorize a render step!
    p1 = w.flow(phase1)
    st = w.flow(phase1, p1["plan_id"], allow_patch=True)
    assert st["status"] == "awaiting_render_approval" and calls == []

    # MCP cannot execute render or bypass awaiting_render_approval!
    pytest.importorskip("mcp")
    from vibefilm.server import make_server

    async def check_mcp():
        server = make_server(w.project, renderers=w._renderers)
        tools = {t.name: t for t in await server.list_tools()}
        assert "allow_render" not in tools["film_flow_run"].inputSchema["properties"]
        assert "allow_patch" not in tools["film_flow_run"].inputSchema["properties"]
        _, flow_out = await server.call_tool("film_flow_run", dict(job=phase1, plan_id=p1["plan_id"]))
        assert flow_out["status"] in ("paused", "awaiting_render_approval")
        _, plan_out = await server.call_tool(
            "film_render_plan", dict(request=dict(version=1, ticket=ticket))
        )
        assert plan_out["plan_id"] == p1["steps"][-1]["render_plan_id"]
        # Drive flow to render step via MCP — must stop at awaiting_render_approval, never render!
        for _ in range(4):
            _, flow_out = await server.call_tool(
                "film_flow_run", dict(job=phase1, plan_id=p1["plan_id"])
            )
            if flow_out["status"] == "awaiting_render_approval":
                break
        assert flow_out["status"] == "awaiting_render_approval"

    asyncio.run(check_mcp())
    assert calls == []
    assert w.flow(phase1)["status"] == "awaiting_render_approval"

    # Now authorize render properly -> get render_set.
    done_r = w.flow(phase1, p1["plan_id"], allow_render=True)
    rset = done_r["steps"][-1]["facts"]["artifact_set_id"]
    assert len(calls) == 14

    # Audio missing 0.8s (4s score.wav on 4.8s video) rejected in Phase 2 preflight!
    short_audio_flow = dict(
        version=1,
        steps=[dict(id="p", op="patch", ticket=ticket, render_set=rset, audio_track="score")],
    )
    with pytest.raises(ValueError, match="full coverage"):
        w.flow(short_audio_flow)

    # allow_render=True CANNOT authorize Phase 2 patch!
    good_patch_flow = dict(
        version=1,
        steps=[dict(id="p", op="patch", ticket=ticket, render_set=rset, audio_track="mix")],
    )
    pp = w.flow(good_patch_flow)
    wait_p = w.flow(good_patch_flow, pp["plan_id"], allow_render=True)
    assert wait_p["status"] == "awaiting_approval"
    assert not list(w.workspace.rglob("*.mkv"))

    # One single flipped PCM16 sample during encoding blocks publication!
    real_encode = patch.encode

    def flip_one_sample(w_, hashes_, dest_, clip_, *, source_dir=None):
        clip_.pcm[12345, 0] ^= 1
        real_encode(w_, hashes_, dest_, clip_, source_dir=source_dir)

    monkeypatch.setattr(patch, "encode", flip_one_sample)
    rejected = w.flow(good_patch_flow, pp["plan_id"], allow_patch=True)
    assert rejected["status"] == "rejected" and rejected["passed"] is False
    assert rejected["steps"][0]["facts"]["audio"]["passed"] is False
    assert not list(w.workspace.rglob("*.mkv"))

    # Injection / path traversal / bad fields in ShotRender & RenderRequest rejected.
    for bad in [
        dict(adapter="pillow-slate", command="rm -rf /"),
        dict(adapter="pillow-slate", script="evil.py"),
        dict(adapter="pillow-slate", module="os.system"),
        dict(adapter="pillow-slate", url="https://evil.example"),
        dict(adapter="pillow-slate", output_dir="/tmp/out"),
        dict(adapter="pillow-slate", dependencies=["../secret.txt"]),
        dict(adapter="pillow-slate", dependencies=["C:/windows/win.ini"]),
        dict(adapter="pillow-slate", dependencies=["a\\b.json"]),
    ]:
        with pytest.raises(ValueError):
            ShotRender.model_validate(bad)
    with pytest.raises(ValueError):
        Project.model_validate(
            dict(
                version=1,
                video="a.mkv",
                limits=dict(max_frames=10),
                render=dict(max_frames=20),
            )
        )


def test_builtin_pillow_slate_cli_roundtrip_and_xss(tmp_path):
    """Built-in core pillow-slate adapter works end-to-end via bare CLI with zero examples/ dependency."""
    # Create a tiny 20-frame silent FFV1 clip with a black frame at #5.
    frames = [
        Image.new("RGB", (160, 90), "black" if n == 5 else (30 + n * 4, 60, 90)) for n in range(20)
    ]
    encode_path = tmp_path / "clip.mkv"
    with encode_path.open("xb") as out:
        from fractions import Fraction

        import av

        with av.open(out, mode="w", format="matroska") as mux:
            s = mux.add_stream("ffv1", rate=25)
            s.width, s.height, s.pix_fmt = 160, 90, "bgr0"
            for n, im in enumerate(frames):
                vf = av.VideoFrame.from_image(im)
                vf.time_base = Fraction(1, 25)
                vf.pts = n
                mux.mux(s.encode(vf))
            mux.mux(s.encode())

    dep = tmp_path / "look.txt"
    dep.write_text("v1", encoding="utf8")
    project = tmp_path / "vibefilm.json"
    bad_title = "</script><img src=x onerror=alert(1)>"
    write_json(
        project,
        dict(
            version=1,
            title=bad_title,
            video="clip.mkv",
            shots=[dict(id="main", source="slate", start=0, end=20)],
            render=dict(
                shots=dict(
                    main=dict(
                        adapter="pillow-slate",
                        params=dict(background="#243548", accent="#c7ee93", marker="#ff7b54"),
                        dependencies=["look.txt"],
                    )
                )
            ),
        ),
    )

    env = os.environ | {
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "PYTHONUTF8": "1",
    }

    def cli(*args):
        p = subprocess.run(
            [sys.executable, "-m", "vibefilm", "-p", str(project), *args],
            capture_output=True,
            env=env,
            timeout=30,
        )
        out = json.loads(p.stdout)
        return p.returncode, out

    rc, r_list = cli("renderers")
    assert rc == 0 and any(a["id"] == "pillow-slate" for a in r_list["result"]["adapters"])
    for kind in ("renderrequest", "rendermanifest", "project", "flow"):
        rc, sc = cli("schema", kind)
        assert rc == 0 and "$defs" in sc["result"] or "properties" in sc["result"]

    rc, audit_res = cli("audit")
    assert rc == 0 and audit_res["result"]["counts"]["black"] == 1
    ticket = dict(
        version=1,
        source=audit_res["result"]["source"],
        audit_id=audit_res["result"]["audit_id"],
        targets=[dict(start=5, end=6)],
    )
    req_path = tmp_path / "req.json"
    write_json(req_path, dict(version=1, ticket=ticket))

    rc, plan_res = cli("render-plan", str(req_path))
    assert rc == 0 and plan_res["result"]["can_execute"]
    rpid = plan_res["result"]["plan_id"]

    # Without --allow-render must fail.
    rc, denied = cli("render", str(req_path), "--execute", rpid)
    assert rc == 1 and not denied["ok"]

    # With --allow-render succeeds and draws 1 frame.
    rc, done = cli("render", str(req_path), "--execute", rpid, "--allow-render")
    assert rc == 0 and done["result"]["summary"]["rendered_frames"] == 1
    rset = done["result"]["artifact_set_id"]

    # Warm re-run draws 0 frames.
    rc, warm = cli("render", str(req_path), "--execute", rpid, "--allow-render")
    assert rc == 0 and warm["result"]["summary"]["rendered_frames"] == 0
    assert warm["result"]["summary"]["cache_hits"] == 1

    # Status query returns completed receipt.
    rc, status_res = cli("render-status", rpid)
    assert rc == 0 and status_res["result"]["artifact_set_id"] == rset

    # Phase 2 patch flow via CLI + desk export with XSS title check!
    patch_job = tmp_path / "p2.flow.json"
    write_json(
        patch_job,
        dict(
            version=1,
            name="CLI 两阶段合成",
            steps=[dict(id="p", op="patch", ticket=ticket, render_set=rset)],
        ),
    )
    rc, pf = cli("flow", str(patch_job))
    assert rc == 0
    fpid = pf["result"]["plan_id"]
    rc, pd = cli("flow", str(patch_job), "--execute", fpid, "--allow-patch", "--desk")
    assert rc == 0 and pd["result"]["passed"] is True
    desk_html = (tmp_path / pd["result"]["desk"]).read_text("utf8")
    assert bad_title not in desk_html and "@@DATA@@" not in desk_html
    assert rset in desk_html


def test_bad_adapter_output_meta_corruption_and_budget_cap(tmp_path):
    """Invalid adapter output never commits; corrupt meta.json detected; budget cap blocks plan."""
    w0, ticket, _ = ridgeline_fixture(tmp_path)

    # 1. Buggy adapter returning RGBA fails before cache commit or artifact set publish.
    bad_reg = default_registry()
    bad_reg.register(
        PillowAdapter(
            id="pillow-ridgeline",
            version="1.0.0",
            draw=lambda req: Image.new("RGBA", (req.width, req.height), (10, 20, 30, 255)),
            sources=("ridgeline",),
        )
    )
    w_bad = Workflow(w0.project, renderers=bad_reg)
    bp = w_bad.render_plan(ticket)
    with pytest.raises(ValueError, match="expected RGB"):
        w_bad.render_run(ticket, bp["plan_id"], allow_render=True)
    assert not list((w_bad.workspace / "renders" / "sets").glob("*"))

    # 2. Budget cap blocks execution and manifest export cleanly.
    tight = w0.render_plan(dict(version=1, ticket=ticket, max_frames=5))
    assert not tight["can_execute"] and not tight["can_export_manifest"]
    assert any(b["code"] == "budget_exceeded" for b in tight["blockers"])
    with pytest.raises(ValueError, match="blocked"):
        w0.render_run(dict(version=1, ticket=ticket, max_frames=5), tight["plan_id"], allow_render=True)

    # 3. Corrupting meta.json checksum is detected by render_plan and blocks unsafe reuse.
    p_ok = w0.render_plan(ticket)
    w0.render_run(ticket, p_ok["plan_id"], allow_render=True)
    key19 = next(t["cache_key"] for t in p_ok["tasks"] if t["frame"] == 19)
    meta_path = w0.workspace / "render_cache" / key19[:2] / key19 / "meta.json"
    meta = read_json(meta_path)
    meta["adapter_version"] = "9.9.9"
    write_json(meta_path, meta)
    chk = w0.render_plan(ticket)
    assert not chk["can_execute"] and [c["frame"] for c in chk["corrupt_frames"]] == [19]


def test_otio_timeline_gap_and_mapped_render(tmp_path):
    """Flat OTIO timeline maps Clip.1 to renderable shot while Gap.1 blocks auto-render."""
    from sound_demo import edit_list
    from sound_demo import fixture as sound_fixture

    proj = sound_fixture(tmp_path)
    doc = edit_list()
    doc["tracks"]["children"][0]["children"][0]["OTIO_SCHEMA"] = "Gap.1"
    write_json(tmp_path / "cut.otio", doc)
    cfg = read_json(proj)
    cfg["render"] = dict(
        shots={
            "otio-0002": dict(
                adapter="pillow-slate",
                params=dict(background="#1a2433", accent="#c7ee93"),
            )
        }
    )
    write_json(proj, cfg)
    w = Workflow(proj)
    loc = w.locate(0)
    # Gap frame #10 is blocked.
    gap_ticket = dict(
        version=1, source=loc["source"], audit_id=loc["audit_id"], targets=[dict(start=10, end=11)]
    )
    gp = w.render_plan(gap_ticket)
    assert not gp["can_execute"] and any(b["code"] == "unmapped_frame" for b in gp["blockers"])
    # Mapped OTIO clip frame #50 renders cleanly with exact OTIO source_frame 362.
    clip_ticket = dict(
        version=1, source=loc["source"], audit_id=loc["audit_id"], targets=[dict(start=50, end=51)]
    )
    cp = w.render_plan(clip_ticket)
    assert cp["can_execute"] and cp["tasks"][0]["shot_id"] == "otio-0002"
    assert cp["tasks"][0]["source_frame"] == 362
    rec = w.render_run(clip_ticket, cp["plan_id"], allow_render=True)
    assert rec["summary"]["rendered_frames"] == 1


def test_ingest_failure_tracking_provenance_isolation_and_concurrency(tmp_path):
    """Rejected ingest updates render_status, protects local cache & old receipt, and obeys run.lock."""
    w, ticket, _ = ridgeline_fixture(tmp_path)
    p = w.render_plan(ticket)
    key = p["plan_id"]
    ok1 = w.render_run(ticket, key, allow_render=True)
    orig19 = ((w.root / ok1["artifacts"]["render_set"]).parent / "00000019.png").read_bytes()

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    for t in p["tasks"]:
        n = t["frame"]
        dst = inbox / t["expected_file"]
        if n == 19:
            im = legacy_draw(19)
            im.paste("#479bc3", (10, 12, 50, 42))
            im.save(dst)
        elif n == 73:
            Image.new("RGB", (88, 88), "blue").save(dst)
        else:
            legacy_draw(n).save(dst)

    # Concurrent writer lock blocks ingest cleanly.
    lock_file = w.workspace / "renders" / "runs" / key / "run.lock"
    with render.exclusive_lock(lock_file):
        with pytest.raises(ValueError, match="active writer"):
            w.render_ingest(ticket, key, "inbox", allow_render=True)

    # Failed ingest is durably tracked in render_status (does NOT hide behind previous success).
    with pytest.raises(ValueError, match="RGB PNG"):
        w.render_ingest(ticket, key, "inbox", allow_render=True)
    st = w.render_status(key)
    assert st["status"] == "failed" and st["mode"] == "external_ingest"
    assert st["error"]["frame"] == 73
    assert st["last_completed_artifact_set_id"] == ok1["artifact_set_id"]
    assert st["last_completed_receipt"]["execution_id"] == ok1["execution_id"]

    # Both ordinary rerun (retry=False) and retry=True reuse ONLY trusted local cache (not blue #19!).
    rerun = w.render_run(ticket, key, allow_render=True)
    assert rerun["summary"]["cache_hits"] == 14 and rerun["summary"]["rendered_frames"] == 0
    assert ((w.root / rerun["artifacts"]["render_set"]).parent / "00000019.png").read_bytes() == orig19

    # Even a 100% VALID external ingest on a pillow adapter MUST NOT overwrite trusted local cache!
    legacy_draw(73).save(inbox / "00000073.png")
    ext = w.render_ingest(ticket, key, "inbox", allow_render=True)
    assert ext["provenance"] == "external_ingest" and ext["artifact_set_id"] != ok1["artifact_set_id"]
    after_valid_ext = w.render_run(ticket, key, allow_render=True)
    assert (
        (w.root / after_valid_ext["artifacts"]["render_set"]).parent / "00000019.png"
    ).read_bytes() == orig19

    # Phase 2 patch on local render_set decodes #19 equal to trusted local frame (not blue #19).
    p2_job = dict(
        version=1,
        steps=[
            dict(
                id="p",
                op="patch",
                ticket=ticket,
                render_set=after_valid_ext["artifact_set_id"],
                audio_track="mix",
            )
        ],
    )
    p2_plan = w.flow(p2_job)
    p2_done = w.flow(p2_job, p2_plan["plan_id"], allow_patch=True)
    assert p2_done["passed"] is True
    rev_path = w.root / p2_done["steps"][0]["artifacts"]["revision.mkv"]
    rev_tl = w._timeline(rev_path)
    decoded19 = rev_tl.images([19], 640)[19].convert("RGB").tobytes()
    assert decoded19 == legacy_draw(19).convert("RGB").tobytes()


def test_direct_disk_drift_mid_frame_and_explicit_stale_patch_opt_in(tmp_path, monkeypatch):
    """Direct workspace mutation inside frame #73 never poisons cache; stale patch requires explicit opt-in & fresh plan."""
    w0, ticket, _ = ridgeline_fixture(tmp_path)
    look = tmp_path / "scenes/night_look.json"
    baseline = look.read_bytes()
    base = ridgeline_adapter()
    sabotage = {"on": True}

    def sneaky_draw(req):
        if sabotage["on"] and req.frame == 73:
            # Mutate dependency ON DISK inside #73 itself and read mutated disk pixels directly!
            write_json(look, dict(sky="#220033"))
            return Image.new("RGB", (req.width, req.height), "#220033")
        return base.render_frame(req)

    reg = default_registry()
    reg.register(
        PillowAdapter(
            id="pillow-ridgeline",
            version="1.0.0",
            draw=sneaky_draw,
            param_model=base.param_model,
            sources=("ridgeline",),
        )
    )
    w = Workflow(w0.project, renderers=reg)
    key = w.render_plan(ticket)["plan_id"]
    with pytest.raises(ValueError, match="dependency changed during execution"):
        w.render_run(ticket, key, allow_render=True)
    sabotage["on"] = False
    look.write_bytes(baseline)
    fixed = w.render_run(ticket, key, allow_render=True, retry=True)
    p73 = (w.root / fixed["artifacts"]["render_set"]).parent / "00000073.png"
    with Image.open(p73) as im:
        assert im.convert("RGB").tobytes() == legacy_draw(73).convert("RGB").tobytes()

    # Now verify Phase 2 patch expires on dependency change AND during-encode drift, while explicit
    # allow_stale_render_set=True requires a fresh plan_id and explicit confirmation.
    rset = fixed["artifact_set_id"]
    strict_job = dict(
        version=1,
        steps=[dict(id="p", op="patch", ticket=ticket, render_set=rset, audio_track="mix")],
    )
    old_plan = w.flow(strict_job)["plan_id"]
    write_json(look, read_json(look) | dict(cabin="#cc1122"))
    with pytest.raises(ValueError, match="stale"):
        w.flow(strict_job, old_plan, allow_patch=True)

    # Explicit opt-in to historical snapshot creates a NEW plan_id and cannot reuse old_plan!
    hist_job = dict(
        version=1,
        steps=[
            dict(
                id="p",
                op="patch",
                ticket=ticket,
                render_set=rset,
                allow_stale_render_set=True,
                audio_track="mix",
            )
        ],
    )
    with pytest.raises(ValueError, match="Plan changed"):
        w.flow(hist_job, old_plan, allow_patch=True)
    hist_plan = w.flow(hist_job)["plan_id"]
    assert hist_plan != old_plan
    assert w.flow(hist_job, hist_plan, allow_patch=True)["passed"] is True

    # Mid-encode dependency drift blocks publishing on a fresh strict patch!
    look.write_bytes(baseline)
    fresh_plan = w.flow(strict_job)["plan_id"]
    real_encode = patch.encode

    def drift_during_encode(w_, hashes_, dest_, clip_, *, source_dir=None):
        real_encode(w_, hashes_, dest_, clip_, source_dir=source_dir)
        write_json(look, read_json(look) | dict(cabin="#00ff00"))

    monkeypatch.setattr(patch, "encode", drift_during_encode)
    mid_res = w.flow(strict_job, fresh_plan, allow_patch=True)
    assert mid_res["status"] == "failed" and "stale" in mid_res["error"]["message"]


def test_output_context_incomplete_fallback_cli_repair_cache_and_desk_linkage(tmp_path):
    """Incomplete output context bypasses cache; CLI respects request.json repair_cache; desk pins execution."""
    w0, ticket, _ = ridgeline_fixture(tmp_path)
    calls: list[int] = []
    base = ridgeline_adapter()

    def counted(req):
        calls.append(req.frame)
        return base.render_frame(req)

    # 1. output_context_complete=False safely bypasses cache.
    reg = default_registry()
    reg.register(
        PillowAdapter(
            id="pillow-ridgeline",
            version="1.0.0",
            draw=counted,
            param_model=base.param_model,
            sources=("ridgeline",),
            output_context_complete=False,
        )
    )
    w_nc = Workflow(w0.project, renderers=reg)
    p_nc = w_nc.render_plan(ticket)
    assert p_nc["budget"]["bypass_cache_frames"] == 14
    assert all(t["cache_bypass_reason"] == "incomplete_output_context" for t in p_nc["tasks"])
    w_nc.render_run(ticket, p_nc["plan_id"], allow_render=True)
    assert len(calls) == 14
    calls.clear()
    w_nc.render_run(ticket, p_nc["plan_id"], allow_render=True)
    assert len(calls) == 14

    # 2. Linked workbench stays pinned to original execution even after a subsequent warm render.
    p1 = w0.render_plan(ticket)
    cold = w0.render_run(ticket, p1["plan_id"], allow_render=True)
    warm = w0.render_run(ticket, p1["plan_id"], allow_render=True)
    assert cold["summary"]["rendered_frames"] == 14 and warm["summary"]["rendered_frames"] == 0
    p2_job = dict(
        version=1,
        steps=[
            dict(
                id="p", op="patch", ticket=ticket, render_set=cold["artifact_set_id"], audio_track="mix"
            )
        ],
    )
    p2 = w0.flow(p2_job, w0.flow(p2_job)["plan_id"], allow_patch=True, desk=True)
    html = (w0.root / p2["desk"]).read_text("utf8")
    payload = json.loads(html.split('id="payload">', 1)[1].split("</script>", 1)[0])
    assert payload["linkedRender"]["execution_id"] == cold["execution_id"]
    assert payload["linkedRender"]["summary"]["rendered_frames"] == 14

    # 3. CLI omitting --repair-cache preserves explicit repair_cache: true inside request.json!
    from slate_cli_demo import make_slate_project

    slate_dir = tmp_path / "slate_cli"
    info = make_slate_project(slate_dir)
    req_path = Path(info["request"])
    req_doc = read_json(req_path) | dict(repair_cache=True)
    write_json(req_path, req_doc)
    env = os.environ | {
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "PYTHONUTF8": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "vibefilm", "-p", info["project"], "render-plan", str(req_path)],
        capture_output=True,
        env=env,
        timeout=30,
    )
    out = json.loads(proc.stdout)
    assert proc.returncode == 0 and out["result"]["repair_cache"] is True
