"""A damaged publication record must not be confused with an abandoned render."""

import pytest
from render_demo import fixture

from vibefilm import render
from vibefilm.flow_desk import _available_render_sets
from vibefilm.media import read_json, write_json


@pytest.mark.parametrize("damage", ["missing_receipt", "bad_checksum"])
def test_repair_cache_preserves_published_owner_with_damaged_receipt(tmp_path, damage):
    w, ticket, _ = fixture(tmp_path)
    first = w.render_plan(ticket)["plan_id"]
    rec = w.render_run(ticket, first, allow_render=True)
    sid = rec["artifact_set_id"]
    manifest = w.root / rec["artifacts"]["render_set"]
    receipt = w.root / rec["artifacts"]["receipt.json"]
    original = manifest.read_bytes()
    saved = receipt.read_bytes()
    if damage == "missing_receipt":
        receipt.unlink()
    else:
        write_json(receipt, read_json(receipt) | {"checksum": "0" * 64})
    assert sid not in _available_render_sets(w)
    other = w.render_plan(ticket, repair_cache=True)["plan_id"]
    assert other != first
    error = None
    try:
        w.render_run(ticket, other, allow_render=True, repair_cache=True)
    except ValueError as exc:
        error = str(exc)
    finally:
        receipt.write_bytes(saved)
    linked = render.published_set_receipt(w, sid)
    print(
        "OWNERSHIP",
        damage,
        "blocked",
        bool(error),
        "manifest_unchanged",
        original == manifest.read_bytes(),
        "original_link",
        linked["execution_id"] == rec["execution_id"],
    )
    assert original == manifest.read_bytes(), "Repair-cache reassigned an already committed set"
    assert error and "receipt" in error.lower()
    assert linked["execution_id"] == rec["execution_id"]
    assert w.render_status(first)["state"]["published_sets"][sid] == rec["execution_id"]
    replay = w.render_run(ticket, other, allow_render=True, repair_cache=True, retry=True)
    assert replay["artifact_set_id"] == sid and replay["status"] == "completed"
    assert original == manifest.read_bytes()


def test_owner_changes_between_initial_read_and_lock(tmp_path, monkeypatch):
    """B observed abandoned A, but C acquired A and is still writing when B locks A."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event

    from test_rc2_adversarial import _spawn_killed_render

    w, ticket, _ = fixture(tmp_path)
    key_a = w.render_plan(ticket)["plan_id"]
    ticket_file = tmp_path / "ticket.json"
    write_json(ticket_file, ticket)
    sid, _ = _spawn_killed_render(
        w, ticket_file, key_a, "local", "before_receipt", tmp_path / "ready.json"
    )
    key_b = w.render_plan(ticket, repair_cache=True)["plan_id"]
    request_c = {"version": 1, "ticket": ticket, "max_frames": 18}
    key_c = w.render_plan(request_c)["plan_id"]
    assert len({key_a, key_b, key_c}) == 3
    owner_lock = w.workspace / "renders" / "runs" / key_a / "run.lock"
    manifest = w.workspace / "renders" / "sets" / sid / "manifest.json"
    take_lock = render.exclusive_lock
    write = render.write_json
    waiting = Event()
    resume = Event()
    writers = []

    def pause_commit(path, data):
        if (
            path.name == "receipt.json"
            and data.get("plan_id") == key_c
            and data.get("status") == "completed"
        ):
            waiting.set()
            assert resume.wait(30)
        write(path, data)

    @contextmanager
    def interleave(path, *args, **kwargs):
        if path == owner_lock and not writers:
            writers.append(None)
            writers[0] = pool.submit(w.render_run, request_c, key_c, allow_render=True)
            assert waiting.wait(20)
            assert read_json(manifest)["render_plan_id"] == key_c
        with take_lock(path, *args, **kwargs):
            yield

    blocked = False
    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as ctx:
        ctx.setattr(render, "exclusive_lock", interleave)
        ctx.setattr(render, "write_json", pause_commit)
        try:
            w.render_run(ticket, key_b, allow_render=True, repair_cache=True)
        except ValueError as exc:
            blocked = "owner" in str(exc) or "active writer" in str(exc)
        finally:
            resume.set()
        committed = writers[0].result(timeout=20)
    assert committed["status"] == "completed" and committed["artifact_set_id"] == sid
    bound = render.published_set_receipt(w, sid)
    print("INTERLEAVE blocked", blocked, "linked_to_live_writer", bound["plan_id"] == key_c)
    assert bound["plan_id"] == key_c and blocked, (
        "B replaced an active owner while holding only the obsolete owner lock"
    )
    again = w.render_run(ticket, key_b, repair_cache=True, allow_render=True, retry=True)
    assert again["artifact_set_id"] == sid
    assert render.published_set_receipt(w, sid)["execution_id"] == committed["execution_id"]
