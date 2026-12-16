"""Deterministic finalization checks on generated fixtures, no real media or external services."""

import json

import pytest
from render_demo import fixture

from vibefilm import patch, render
from vibefilm.media import read_json, write_json


def local_pass(folder):
    w, ticket, _ = fixture(folder)
    plan = w.render_plan(ticket)
    result = w.render_run(ticket, plan["plan_id"], allow_render=True)
    job = {
        "version": 1,
        "steps": [
            {
                "id": "assemble",
                "op": "patch",
                "ticket": ticket,
                "render_set": result["artifact_set_id"],
                "audio_track": "mix",
            }
        ],
    }
    return w, plan, result, job


@pytest.mark.parametrize("when", ["project_during_encode", "palette_during_audio_check"])
def test_live_inputs_before_revision_publication(tmp_path, monkeypatch, when):
    """Save changed settings on disk during a real patch run, without changing the encoder output."""
    w, plan, _, job = local_pass(tmp_path)
    old = w.flow(job)["plan_id"]
    edited = []
    if when == "project_during_encode":
        original = patch.read_frame

        def save_project(workflow, n, **kwargs):
            frame = original(workflow, n, **kwargs)
            if not edited:
                config = read_json(w.project)
                config["render"]["shots"]["night"]["params"]["star_count"] = 84
                write_json(w.project, config)
                edited.append(n)
            return frame

        monkeypatch.setattr(patch, "read_frame", save_project)
    else:
        original = patch.check_audio

        def save_palette(*args, **kwargs):
            palette = w.root / "scenes/night_look.json"
            write_json(palette, read_json(palette) | {"cabin": "#aa1122"})
            edited.append(73)
            return original(*args, **kwargs)

        monkeypatch.setattr(patch, "check_audio", save_palette)
    try:
        done = w.flow(job, old, allow_patch=True)
    except ValueError as exc:
        done = {"status": "blocked", "error": str(exc)}
    assert edited, "The requested edit point must really be reached"
    fresh = w.render_plan(plan["ticket"])
    assert fresh["plan_id"] != plan["plan_id"] and fresh["budget"]["render_frames"] == 1
    revisions = list(w.workspace.rglob("revision-*.mkv"))
    print(
        json.dumps(
            {
                "case": when,
                "status": done["status"],
                "passed": done.get("passed"),
                "published_revisions": len(revisions),
                "changed_render_plan": True,
                "redraw_required": fresh["budget"]["render_frames"],
            }
        )
    )
    assert not revisions, "Live inputs changed but a revision was still published"
    assert done["status"] not in ("completed", "running") and done.get("passed") is not True


def test_failed_external_cache_write_cannot_leave_usable_set(tmp_path, monkeypatch):
    """Simulate one I/O error after PNG validation. Failure must not leave a selectable batch."""
    w, plan, first, job = local_pass(tmp_path)
    key = plan["plan_id"]
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    frames = (w.root / first["artifacts"]["render_set"]).parent
    for task in plan["tasks"]:
        name = task["expected_file"]
        (inbox / name).write_bytes((frames / name).read_bytes())
    sets = w.workspace / "renders/sets"
    before = set(sets.glob("*/manifest.json"))
    original = render._commit_cache_entry
    calls = []

    def io_error(*args, **kwargs):
        if kwargs.get("provenance") == "external_ingest":
            calls.append(1)
            if len(calls) == 2:
                raise OSError("synthetic cache write failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(render, "_commit_cache_entry", io_error)
    try:
        result = w.render_ingest(plan["ticket"], key, "inbox", allow_render=True)
    except (OSError, ValueError):
        result = None
    status = w.render_status(key)
    if result and result.get("status") == "completed":
        # Implementations may treat cache population as optional after a durable commit.
        assert status["status"] == "completed" and status["artifact_set_id"] == result["artifact_set_id"]
        assert status["receipt"]["status"] == "completed"
        return
    assert status["status"] == "failed"
    assert status["last_completed_artifact_set_id"] == first["artifact_set_id"]
    new = set(sets.glob("*/manifest.json")) - before
    usable = []
    for path in new:
        job["steps"][0]["render_set"] = path.parent.name
        try:
            preflight = w.flow(job)
        except ValueError:
            continue
        if preflight["status"] == "planned":
            usable.append(path.parent.name)
    print(
        json.dumps(
            {
                "case": "external_cache_io",
                "status": status["status"],
                "new_sets": len(new),
                "accepted_for_patch_preflight": len(usable),
                "previous_success_preserved": True,
            }
        )
    )
    assert not usable, "A failed ingest left a new set that passes patch preflight"


def test_snapshot_mutation_cannot_poison_retry(tmp_path, monkeypatch):
    from PIL import Image
    from repair_demo import draw

    from vibefilm.renderers import PillowAdapter

    w, ticket, _ = fixture(tmp_path)
    key = w.render_plan(ticket)["plan_id"]
    original = PillowAdapter.render_frame
    observed = []

    def draw_and_save(adapter, request):
        if request.frame == 73:
            rel, snapshot, _ = request.dependencies[0]
            assert snapshot != w.root / rel
            observed.append(request.frame)
            write_json(snapshot, {"sky": "#001122"})
        return original(adapter, request)

    with monkeypatch.context() as ctx:
        ctx.setattr(PillowAdapter, "render_frame", draw_and_save)
        try:
            w.render_run(ticket, key, allow_render=True)
        except (ValueError, PermissionError):
            pass
    assert observed == [73]
    retry = w.render_run(ticket, key, retry=True, allow_render=True)
    frame = (w.root / retry["artifacts"]["render_set"]).parent / "00000073.png"
    with Image.open(frame) as im:
        assert im.convert("RGB").tobytes() == draw(73).tobytes(), "Snapshot edit survived a clean retry"


def test_validation_interrupt_is_not_reported_as_old_success(tmp_path, monkeypatch):
    w, plan, first, _ = local_pass(tmp_path)
    key = plan["plan_id"]
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    frames = (w.root / first["artifacts"]["render_set"]).parent
    for task in plan["tasks"]:
        name = task["expected_file"]
        (inbox / name).write_bytes((frames / name).read_bytes())
    original = render.validate_png_bytes

    def interrupt(raw, width, height, label="frame"):
        if label == "ingest:#33":
            raise KeyboardInterrupt
        return original(raw, width, height, label)

    with monkeypatch.context() as ctx:
        ctx.setattr(render, "validate_png_bytes", interrupt)
        with pytest.raises(KeyboardInterrupt):
            w.render_ingest(plan["ticket"], key, "inbox", allow_render=True)
    state = w.render_status(key)
    assert state["status"] in ("running", "interrupted", "failed"), (
        "Interrupted ingest reported as completed"
    )
    assert (
        state["mode"] == "external_ingest"
        and state["last_completed_artifact_set_id"] == first["artifact_set_id"]
    )
    retried = w.render_ingest(plan["ticket"], key, "inbox", allow_render=True, retry=True)
    assert retried["status"] == "completed"


def test_missing_execution_receipt_never_substitutes_different_set(tmp_path, monkeypatch):
    from vibefilm.flow_desk import _linked_render_receipt

    w, plan, first, job = local_pass(tmp_path)
    key = plan["plan_id"]
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    frames = (w.root / first["artifacts"]["render_set"]).parent
    for task in plan["tasks"]:
        name = task["expected_file"]
        (inbox / name).write_bytes((frames / name).read_bytes())
    second = w.render_ingest(plan["ticket"], key, "inbox", allow_render=True)
    assert second["artifact_set_id"] != first["artifact_set_id"]
    original = render.load_execution_receipt

    def missing_original(workflow, plan_id, execution_id):
        return (
            None if execution_id == first["execution_id"] else original(workflow, plan_id, execution_id)
        )

    monkeypatch.setattr(render, "load_execution_receipt", missing_original)
    linked = _linked_render_receipt(w, job)
    assert linked is None or linked["execution_id"] == first["execution_id"], (
        "Desk substituted another set's receipt"
    )
