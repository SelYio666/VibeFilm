"""Drop into VibeFilm/tests; run python -m pytest -q tests/test_handoff_recovery.py.

Acceptance additions: all edits touch synthetic pytest temp projects only.
"""

import pytest
from PIL import Image
from render_demo import fixture
from repair_demo import draw
from ridgeline_renderer import ridgeline_adapter, ridgeline_registry

from vibefilm.media import read_json, write_json
from vibefilm.renderers import PillowAdapter, default_registry
from vibefilm.workflow import Workflow


def artifact(w, receipt, frame):
    directory = (w.root / receipt["artifacts"]["render_set"]).parent
    return directory / f"{frame:08d}.png"


def pixels(path):
    with Image.open(path) as im:
        return im.convert("RGB").tobytes()


def register(w, callback):
    reg = default_registry()
    reg.register(
        PillowAdapter(
            id="pillow-ridgeline",
            version="1.0.0",
            draw=callback,
            param_model=ridgeline_adapter().param_model,
            sources=("ridgeline",),
            bind_output_frame=True,
        )
    )
    return Workflow(w.project, renderers=reg)


def test_rejected_batch_cannot_change_next_local_render(tmp_path):
    """One invalid late frame must not let earlier files replace verified local cache entries."""
    w, ticket, _ = fixture(tmp_path)
    plan = w.render_plan(ticket)
    key = plan["plan_id"]
    original = w.render_run(ticket, key, allow_render=True)
    expected = pixels(artifact(w, original, 19))
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    for task in plan["tasks"]:
        n = task["frame"]
        dest = inbox / task["expected_file"]
        if n == 19:
            with Image.open(artifact(w, original, n)) as im:
                im.paste("#479bc3", (10, 12, 50, 42))
                im.save(dest)
        elif n == 73:
            Image.new("RGB", (88, 88), "blue").save(dest)
        else:
            dest.write_bytes(artifact(w, original, n).read_bytes())
    with pytest.raises(ValueError):
        w.render_ingest(ticket, key, "inbox", allow_render=True)
    after = w.render_run(ticket, key, allow_render=True, retry=True)
    actual = pixels(artifact(w, after, 19))
    assert actual != pixels(inbox / "00000019.png"), "Rejected external PNG leaked into local render"
    assert actual == expected, "The authorized local render must be unchanged"


def test_finished_flow_reopens_after_warm_run(tmp_path):
    w, ticket, job = fixture(tmp_path)
    job["steps"] = job["steps"][-1:]
    key = w.flow(job)["plan_id"]
    done = w.flow(job, key, allow_render=True)
    assert done["status"] == "completed"
    warm = w.render_run(ticket, w.render_plan(ticket)["plan_id"], allow_render=True)
    assert warm["summary"]["cache_hits"] == 14
    fresh = Workflow(w.project, renderers=ridgeline_registry())
    reopened = fresh.flow(job)
    assert reopened["status"] == "completed" and reopened["plan_id"] == key
    assert reopened["steps"][-1]["facts"]["summary"]["rendered_frames"] == 14
    # The fix must preserve tampering checks rather than skipping artifact verification.
    p = artifact(w, warm, 19)
    p.write_bytes(b"changed")
    with pytest.raises(ValueError):
        fresh.flow(job)


def test_patch_approval_expires_on_dependency_change(tmp_path):
    w, ticket, _ = fixture(tmp_path)
    key = w.render_plan(ticket)["plan_id"]
    first = w.render_run(ticket, key, allow_render=True)
    job = dict(
        version=1,
        steps=[
            dict(
                id="patch",
                op="patch",
                ticket=ticket,
                render_set=first["artifact_set_id"],
                audio_track="mix",
            )
        ],
    )
    old = w.flow(job)["plan_id"]
    palette = tmp_path / "scenes/night_look.json"
    write_json(palette, read_json(palette) | dict(cabin="#ab0000"))
    updated = w.render_plan(ticket)
    assert updated["plan_id"] != key and updated["budget"]["render_frames"] == 1
    try:
        result = w.flow(job, old, allow_patch=True)
    except ValueError:
        pass
    else:
        assert result["status"] not in ("completed", "running") and result["passed"] is not True, (
            "Old patch approval was still valid after its declared input changed"
        )
    assert not list(w.workspace.rglob("revision-*.mkv"))
    # A freshly rendered set with a new approval must still work.
    next_set = w.render_run(ticket, updated["plan_id"], allow_render=True)
    job["steps"][0]["render_set"] = next_set["artifact_set_id"]
    new = w.flow(job)["plan_id"]
    assert new != old and w.flow(job, new, allow_patch=True)["passed"]


def test_drift_then_restore_and_retry_cannot_reuse_wrong_pixels(tmp_path):
    original, ticket, _ = fixture(tmp_path)
    look = tmp_path / "scenes/night_look.json"
    baseline = look.read_bytes()
    base = ridgeline_adapter()
    active = True

    def render(req):
        image = base.render_frame(req)
        if active and req.frame == 19:
            write_json(look, dict(sky="#001122"))
        return image

    w = register(original, render)
    key = w.render_plan(ticket)["plan_id"]
    with pytest.raises(ValueError):
        w.render_run(ticket, key, allow_render=True)
    active = False
    look.write_bytes(baseline)
    assert w.render_plan(ticket)["plan_id"] == key
    retry = w.render_run(ticket, key, allow_render=True, retry=True)
    assert pixels(artifact(w, retry, 73)) == draw(73).tobytes(), (
        "Restored inputs reused frame drawn with changed palette"
    )


def test_bound_adapter_keys_local_frame_when_shot_start_changes(tmp_path):
    original, ticket, _ = fixture(tmp_path)

    def render(req):
        return Image.new("RGB", (req.width, req.height), (req.local_frame, 10, 20))

    w = register(original, render)
    ticket["targets"] = [dict(start=73, end=74)]
    first = w.render_plan(ticket)
    assert first["tasks"][0]["local_frame"] == 13
    a = w.render_run(ticket, first["plan_id"], allow_render=True)
    assert pixels(artifact(w, a, 73))[:3] == bytes([13, 10, 20])
    conf = read_json(w.project)
    conf["shots"][0]["end"] = 61
    conf["shots"][1].update(start=61, source_start=61)
    write_json(w.project, conf)
    w = register(original, render)
    ticket["audit_id"] = w.audit()["audit_id"]
    second = w.render_plan(ticket)
    task = second["tasks"][0]
    assert task["local_frame"] == 12 and task["source_frame"] == task["frame"] == 73
    b = w.render_run(ticket, second["plan_id"], allow_render=True)
    assert pixels(artifact(w, b, 73))[:3] == bytes([12, 10, 20]), "Cache hit for wrong shot-local frame"
