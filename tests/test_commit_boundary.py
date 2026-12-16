"""Kill only a fixture worker between render directory rename and final commit."""

import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from render_demo import fixture
from test_fault_recovery import _make_inbox_from_set

from vibefilm import render
from vibefilm.flow_desk import _available_render_sets, _linked_render_receipt
from vibefilm.media import read_json, write_json


@pytest.mark.parametrize("mode", ["local", "external_ingest"])
@pytest.mark.parametrize("stop", ["before_receipt", "before_completed_state"])
def test_publication_boundary(tmp_path, mode, stop):
    w, ticket, _ = fixture(tmp_path)
    plan = w.render_plan(ticket)
    key = plan["plan_id"]
    original = None
    if mode == "external_ingest":
        original = w.render_run(ticket, key, allow_render=True)
        _make_inbox_from_set(w, plan, original, "inbox", tint_19="#2266aa")
    before = set(_available_render_sets(w))
    ticket_path = tmp_path / "boundary-ticket.json"
    write_json(ticket_path, ticket)
    signal = tmp_path / "worker-ready.json"
    worker = textwrap.dedent(f"""
        import json, sys, time
        from pathlib import Path
        sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / "examples")!r})
        sys.path.insert(0, {str(Path(render.__file__).resolve().parents[1])!r})
        from ridgeline_renderer import ridgeline_registry
        from vibefilm import render
        from vibefilm.media import read_json
        from vibefilm.workflow import Workflow
        w = Workflow(Path({str(w.project)!r}), renderers=ridgeline_registry())
        ticket = read_json(Path({str(ticket_path)!r}))
        orig = render.write_json
        def pause(path, obj):
            if Path(path).name == 'receipt.json' and obj.get('status') == 'completed':
                if {stop!r} == 'before_completed_state':
                    orig(path, obj)
                Path({str(signal)!r}).write_text(json.dumps([obj['artifact_set_id'], obj['execution_id']]))
                time.sleep(50)
                raise RuntimeError('worker timed out')
            return orig(path, obj)
        render.write_json = pause
        if {mode!r} == 'local':
            w.render_run(ticket, {key!r}, allow_render=True)
        else:
            w.render_ingest(ticket, {key!r}, 'inbox', allow_render=True)
    """)
    with subprocess.Popen([sys.executable, "-c", worker], stderr=subprocess.PIPE) as child:
        try:
            until = time.monotonic() + 25
            while not signal.exists() and time.monotonic() < until:
                if child.poll() is not None:
                    pytest.fail(child.stderr.read().decode(errors="replace"))
                time.sleep(0.05)
            assert signal.exists()
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
    sid, dead = read_json(signal)
    assert sid not in before
    st = w.render_status(key)
    assert st["status"] == "running"
    job = {
        "version": 1,
        "steps": [
            {"op": "patch", "id": "assemble", "ticket": ticket, "render_set": sid, "audio_track": "mix"}
        ],
    }
    snap = {"steps": [{"op": "patch", "render_set": sid}]}
    visible = sid in _available_render_sets(w)
    linked = _linked_render_receipt(w, snap)
    try:
        phase = w.flow(job)
    except ValueError:
        phase = None
    patch_ok = False
    if phase is not None:
        outcome = w.flow(job, phase["plan_id"], allow_patch=True)
        patch_ok = outcome.get("passed") is True and outcome["status"] == "completed"
    assert before <= set(_available_render_sets(w))
    if original:
        assert st["last_completed_artifact_set_id"] == original["artifact_set_id"]

    def replay(retry):
        if mode == "local":
            return w.render_run(ticket, key, allow_render=True, retry=retry)
        return w.render_ingest(ticket, key, "inbox", allow_render=True, retry=retry)

    with pytest.raises(ValueError, match="retry"):
        replay(False)
    success = replay(True)
    assert success["status"] == "completed" and success["artifact_set_id"] == sid
    assert success["execution_id"] != dead
    manifest = read_json(w.root / success["artifacts"]["render_set"])
    after = _linked_render_receipt(w, snap)
    result = dict(
        mode=mode,
        stop=stop,
        prior_preserved=before <= set(_available_render_sets(w)),
        visible_before_retry=visible,
        linked_before_retry=linked is not None,
        patch_planned_before_retry=phase is not None,
        patch_passed_before_retry=patch_ok,
        retry_status=success["status"],
        points_to_dead_execution=manifest["render_execution_id"] == dead,
        linked_to_retry=bool(after and after["execution_id"] == success["execution_id"]),
        visible_after_retry=sid in _available_render_sets(w),
    )
    print("BOUNDARY " + json.dumps(result, sort_keys=True), flush=True)
    assert not visible and linked is None and phase is None, result
    assert manifest["render_execution_id"] == success["execution_id"] and result["linked_to_retry"]
    assert result["visible_after_retry"] and result["prior_preserved"]
    assert w.flow(job)["status"] == "planned"
    warm = replay(False)
    assert warm["status"] == "completed" and warm["artifact_set_id"] == sid
    assert _linked_render_receipt(w, snap)["execution_id"] == success["execution_id"]
    assert w.flow(job)["status"] == "planned"


@pytest.mark.parametrize("component", ["local", "external_ingest", "flow"])
def test_interrupt_after_successful_checkpoint(tmp_path, monkeypatch, component):
    """A signal after atomic replace cannot unpublish a durable result."""
    from vibefilm import flow

    w, ticket, _ = fixture(tmp_path)
    plan = w.render_plan(ticket)
    key = plan["plan_id"]
    mod = render
    if component != "local":
        prior = w.render_run(ticket, key, allow_render=True)
        if component == "flow":
            mod = flow
            job = {
                "version": 1,
                "steps": [
                    {
                        "id": "assemble",
                        "op": "patch",
                        "ticket": ticket,
                        "render_set": prior["artifact_set_id"],
                        "audio_track": "mix",
                    }
                ],
            }
            flow_key = w.flow(job)["plan_id"]
        else:
            _make_inbox_from_set(w, plan, prior, "inbox", tint_19="#235577")
    actual = mod.write_json

    def interrupt_after_save(path, data):
        actual(path, data)
        if Path(path).name == "state.json" and data.get("state", {}).get("status") == "completed":
            raise KeyboardInterrupt("after replace")

    with monkeypatch.context() as ctx:
        ctx.setattr(mod, "write_json", interrupt_after_save)
        with pytest.raises(KeyboardInterrupt, match="after replace"):
            if component == "flow":
                w.flow(job, flow_key, allow_patch=True)
            elif component == "external_ingest":
                w.render_ingest(ticket, key, "inbox", allow_render=True)
            else:
                w.render_run(ticket, key, allow_render=True)
    if component == "flow":
        restored = w.flow(job)
        assert restored["status"] == "completed"
        assert (w.root / restored["steps"][0]["artifacts"]["revision.mkv"]).is_file()
    else:
        st = w.render_status(key)
        assert st["status"] == "completed" and st["receipt"]
        assert st["artifact_set_id"] in _available_render_sets(w)
        assert (w.root / st["receipt"]["artifacts"]["render_set"]).is_file()
