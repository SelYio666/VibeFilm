"""Adversarial stress tests for 0.7.2rc2: double hard-kills, post-commit interrupts, legacy v1 upgrades, and cross-plan recovery."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from PIL import Image
from render_demo import fixture
from test_fault_recovery import _make_inbox_from_set

from vibefilm import __version__, flow, render
from vibefilm.flow_desk import _available_render_sets, _linked_render_receipt
from vibefilm.media import digest, fingerprint, read_json, write_json
from vibefilm.workflow import Workflow


def _spawn_killed_render(
    w: Workflow,
    ticket_path: Path,
    plan_id: str,
    mode: str,
    stop: str,
    signal_path: Path,
    *,
    retry: bool = False,
    inbox_name: str = "inbox",
) -> tuple[str, str]:
    """Run a real child process that pauses at before_receipt or before_completed_state and kill it hard."""
    signal_path.unlink(missing_ok=True)
    worker = textwrap.dedent(
        f"""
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
            if Path(path).name == "receipt.json" and obj.get("status") == "completed":
                if {stop!r} == "before_completed_state":
                    orig(path, obj)
                Path({str(signal_path)!r}).write_text(
                    json.dumps([obj["artifact_set_id"], obj["execution_id"]]), encoding="utf-8"
                )
                time.sleep(50)
                raise RuntimeError("worker timed out")
            return orig(path, obj)

        render.write_json = pause
        if {mode!r} == "local":
            w.render_run(ticket, {plan_id!r}, allow_render=True, retry={retry!r})
        else:
            w.render_ingest(ticket, {plan_id!r}, {inbox_name!r}, allow_render=True, retry={retry!r})
        """
    )
    with subprocess.Popen([sys.executable, "-c", worker], stderr=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 25
            while not signal_path.exists() and time.monotonic() < deadline:
                if child.poll() is not None:
                    pytest.fail(child.stderr.read().decode(errors="replace"))
                time.sleep(0.05)
            assert signal_path.exists(), "Worker never reached commit boundary"
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
    sid, dead_exec = read_json(signal_path)
    return sid, dead_exec


def _downgrade_run_to_legacy_v1(
    w: Workflow,
    plan_id: str,
    set_ids: list[str],
    *,
    last_completed_set: str | None,
    last_completed_exec: str | None,
    status: str = "completed",
    legacy_plan_id: str | None = None,
    engine: str = __version__,
) -> str:
    """Convert real rc2 run & sets on disk into an authentic legacy v1 (no published_sets) layout."""
    effective_plan_id = legacy_plan_id or plan_id
    src_run_dir = w.workspace / "renders" / "runs" / plan_id
    dst_run_dir = w.workspace / "renders" / "runs" / effective_plan_id
    if effective_plan_id != plan_id:
        src_run_dir.rename(dst_run_dir)

    # Rewrite execution receipts if plan_id was shifted to simulate a prior VibeFilm version.
    execs_dir = dst_run_dir / "executions"
    if execs_dir.is_dir():
        for rec_path in execs_dir.glob("*/receipt.json"):
            rec = read_json(rec_path)
            rec.pop("checksum", None)
            rec["engine"] = engine
            rec["plan_id"] = effective_plan_id
            rec["checksum"] = digest(rec)
            write_json(rec_path, rec)

    # Rewrite run state without published_sets (exact v0.7.1 / v0.7.2rc1 schema).
    st_path = dst_run_dir / "state.json"
    st_pkt = read_json(st_path)
    st = st_pkt["state"]
    st.pop("published_sets", None)
    st["plan_id"] = effective_plan_id
    st["status"] = status
    st["last_completed_artifact_set_id"] = last_completed_set
    st["last_completed_execution_id"] = last_completed_exec
    st["artifact_set_id"] = last_completed_set if status == "completed" else None
    write_json(st_path, {"state": st, "checksum": digest(st)})

    # Rewrite set manifests to version=1 with valid checksums.
    for sid in set_ids:
        mpath = w.workspace / "renders" / "sets" / sid / "manifest.json"
        m = read_json(mpath)
        m.pop("checksum", None)
        m["version"] = 1
        m["engine"] = engine
        m["render_plan_id"] = effective_plan_id
        m["checksum"] = digest(m)
        write_json(mpath, m)
    return effective_plan_id


def test_double_consecutive_hard_kills_and_alternating_local_external_batches(tmp_path):
    """Two consecutive hard kills (before_receipt then before_completed_state) followed by alternating local/external batches."""
    w, ticket, _ = fixture(tmp_path)
    plan = w.render_plan(ticket)
    key = plan["plan_id"]
    ticket_path = tmp_path / "ticket.json"
    write_json(ticket_path, ticket)
    sig = tmp_path / "sig.json"

    # 1. Consecutive hard kills on local render: attempt 1 before_receipt, attempt 2 before_completed_state.
    sid_local_1, dead1 = _spawn_killed_render(
        w, ticket_path, key, "local", "before_receipt", sig, retry=False
    )
    assert sid_local_1 not in _available_render_sets(w)
    assert w.render_status(key)["status"] == "running"
    assert w.render_status(key)["receipt"] is None

    sid_local_2, dead2 = _spawn_killed_render(
        w, ticket_path, key, "local", "before_completed_state", sig, retry=True
    )
    assert sid_local_2 == sid_local_1 and dead2 != dead1
    assert sid_local_1 not in _available_render_sets(w)
    assert w.render_status(key)["status"] == "running"
    assert w.render_status(key)["receipt"] is None

    # Build two distinct external inboxes from the verified uncommitted local PNGs.
    local_dir = w.workspace / "renders" / "sets" / sid_local_1
    for name, tint in (("inbox_a", "#2266aa"), ("inbox_b", "#339955")):
        inbox = tmp_path / name
        inbox.mkdir()
        for task in plan["tasks"]:
            fname = task["expected_file"]
            if task["frame"] == 19:
                with Image.open(local_dir / fname) as im:
                    rgb = im.convert("RGB")
                    rgb.paste(tint, (8, 8, 48, 36))
                    rgb.save(inbox / fname)
            else:
                (inbox / fname).write_bytes((local_dir / fname).read_bytes())

    # 2. Switch to external_ingest and kill twice consecutively as well!
    sid_ext_a1, dead3 = _spawn_killed_render(
        w, ticket_path, key, "external_ingest", "before_receipt", sig, retry=True, inbox_name="inbox_a"
    )
    sid_ext_a2, dead4 = _spawn_killed_render(
        w,
        ticket_path,
        key,
        "external_ingest",
        "before_completed_state",
        sig,
        retry=True,
        inbox_name="inbox_a",
    )
    assert sid_ext_a1 == sid_ext_a2 and sid_ext_a1 != sid_local_1 and dead4 != dead3
    assert _available_render_sets(w) == []

    # 3. Recover external inbox_a first; local set must STILL remain invisible & rejected until local commits!
    with pytest.raises(ValueError, match="retry"):
        w.render_ingest(ticket, key, "inbox_a", allow_render=True, retry=False)
    rec_ext_a = w.render_ingest(ticket, key, "inbox_a", allow_render=True, retry=True)
    assert rec_ext_a["status"] == "completed" and rec_ext_a["artifact_set_id"] == sid_ext_a1
    assert rec_ext_a["execution_id"] not in {dead1, dead2, dead3, dead4}
    assert _available_render_sets(w) == [sid_ext_a1]

    local_patch_job = {
        "version": 1,
        "steps": [
            {"id": "p", "op": "patch", "ticket": ticket, "render_set": sid_local_1, "audio_track": "mix"}
        ],
    }
    with pytest.raises(ValueError, match="Uncommitted render_set"):
        w.flow(local_patch_job)

    # 4. Alternate back to local render -> adopts abandoned local dir cleanly; both sets become committed & usable!
    rec_local = w.render_run(ticket, key, allow_render=True)
    assert rec_local["status"] == "completed" and rec_local["artifact_set_id"] == sid_local_1
    assert rec_local["execution_id"] not in {dead1, dead2, dead3, dead4}
    assert set(_available_render_sets(w)) == {sid_local_1, sid_ext_a1}

    # 5. Add a second external batch (inbox_b), plus a warm re-ingest of inbox_a -> all 3 remain linked to first commits.
    rec_ext_b = w.render_ingest(ticket, key, "inbox_b", allow_render=True)
    assert rec_ext_b["artifact_set_id"] not in {sid_local_1, sid_ext_a1}
    warm_ext_a = w.render_ingest(ticket, key, "inbox_a", allow_render=True)
    assert warm_ext_a["artifact_set_id"] == sid_ext_a1

    assert set(_available_render_sets(w)) == {sid_local_1, sid_ext_a1, rec_ext_b["artifact_set_id"]}
    for expected_rec in (rec_local, rec_ext_a, rec_ext_b):
        snap = {"steps": [{"op": "patch", "render_set": expected_rec["artifact_set_id"]}]}
        linked = _linked_render_receipt(w, snap)
        assert linked is not None and linked["execution_id"] == expected_rec["execution_id"]
        job = {
            "version": 1,
            "steps": [
                {
                    "id": "p",
                    "op": "patch",
                    "ticket": ticket,
                    "render_set": expected_rec["artifact_set_id"],
                    "audio_track": "mix",
                }
            ],
        }
        assert w.flow(job)["status"] == "planned"


def test_legacy_v1_multibatch_upgrade_rerender_and_historical_revision_access(tmp_path):
    """Upgrading a legacy v1 project with multiple batches keeps last committed set usable, historical revision read-only, and lets earlier sets be re-rendered cleanly."""
    w, ticket, _ = fixture(tmp_path)
    plan = w.render_plan(ticket)
    key = plan["plan_id"]
    rec_local = w.render_run(ticket, key, allow_render=True)
    sid_local = rec_local["artifact_set_id"]

    # Publish a historical Phase-2 revision from set_local before simulating legacy v1 upgrade.
    p2_local = {
        "version": 1,
        "steps": [
            {"id": "p", "op": "patch", "ticket": ticket, "render_set": sid_local, "audio_track": "mix"}
        ],
    }
    p2_done = w.flow(p2_local, w.flow(p2_local)["plan_id"], allow_patch=True)
    assert p2_done["passed"] is True
    rev1_rel = p2_done["steps"][0]["artifacts"]["revision.mkv"]
    rev1_sha = fingerprint(w.root / rev1_rel)

    _make_inbox_from_set(w, plan, rec_local, "inbox_ext", tint_19="#2266aa")
    rec_ext = w.render_ingest(ticket, key, "inbox_ext", allow_render=True)
    sid_ext = rec_ext["artifact_set_id"]

    # Convert workspace into an authentic legacy 0.7.2rc1 layout (different legacy plan_id + v1 manifests + no published_sets).
    legacy_plan_id = "0" * 24
    _downgrade_run_to_legacy_v1(
        w,
        key,
        [sid_local, sid_ext],
        last_completed_set=sid_ext,
        last_completed_exec=rec_ext["execution_id"],
        status="completed",
        legacy_plan_id=legacy_plan_id,
    )

    # 1. Explicit compatibility boundary: last committed legacy set (sid_ext) IS visible & patchable;
    #    earlier unprovable legacy set (sid_local) is NOT visible and asks user to re-render.
    assert _available_render_sets(w) == [sid_ext]
    p2_ext = {
        "version": 1,
        "steps": [
            {"id": "p", "op": "patch", "ticket": ticket, "render_set": sid_ext, "audio_track": "mix"}
        ],
    }
    assert w.flow(p2_ext)["status"] == "planned"
    with pytest.raises(ValueError, match="re-render"):
        w.flow(p2_local)

    # 2. Historical revision from sid_local remains read-only verifiable without re-authorizing sid_local!
    ro_proj = tmp_path / "ro_legacy.vibefilm.json"
    write_json(ro_proj, read_json(w.project) | {"reference": rev1_rel})
    assert Workflow(ro_proj).verify(ticket)["passed"] is True
    assert fingerprint(w.root / rev1_rel) == rev1_sha

    # 3. Following the "re-render" guidance on rc2 MUST succeed (must NOT deadlock on the legacy v1 directory!).
    new_plan = w.render_plan(ticket)
    assert new_plan["plan_id"] != legacy_plan_id
    rerendered = w.render_run(ticket, new_plan["plan_id"], allow_render=True)
    assert rerendered["status"] == "completed" and rerendered["artifact_set_id"] == sid_local
    assert set(_available_render_sets(w)) == {sid_local, sid_ext}
    assert w.flow(p2_local)["status"] == "completed"
    assert w.flow(p2_local | {"name": "Fresh Re-render Patch"})["status"] == "planned"
    assert w.flow(p2_ext)["status"] == "planned"


@pytest.mark.parametrize("action", ["warm_rerun", "rejected_ingest", "valid_ingest"])
def test_legacy_v1_same_plan_preserves_committed_set_across_new_runs(tmp_path, action):
    """A legacy v1 state upgraded in place must not invalidate its provably committed set on warm rerun or external ingest."""
    w, ticket, _ = fixture(tmp_path)
    plan = w.render_plan(ticket)
    key = plan["plan_id"]
    rec1 = w.render_run(ticket, key, allow_render=True)
    sid1 = rec1["artifact_set_id"]
    _make_inbox_from_set(w, plan, rec1, "inbox_good", tint_19="#2266aa")
    inbox_bad = _make_inbox_from_set(w, plan, rec1, "inbox_bad", tint_19="#aa2222")
    Image.new("RGB", (40, 40), "blue").save(inbox_bad / "00000073.png")

    _downgrade_run_to_legacy_v1(
        w,
        key,
        [sid1],
        last_completed_set=sid1,
        last_completed_exec=rec1["execution_id"],
        status="completed",
    )
    assert _available_render_sets(w) == [sid1]

    p2_job1 = {
        "version": 1,
        "steps": [
            {"id": "p", "op": "patch", "ticket": ticket, "render_set": sid1, "audio_track": "mix"}
        ],
    }

    if action == "warm_rerun":
        warm = w.render_run(ticket, key, allow_render=True)
        assert warm["status"] == "completed" and warm["artifact_set_id"] == sid1
        assert warm["summary"]["cache_hits"] == 14
        assert sid1 in _available_render_sets(w)
        assert w.flow(p2_job1)["status"] == "planned"
    elif action == "rejected_ingest":
        with pytest.raises(ValueError):
            w.render_ingest(ticket, key, "inbox_bad", allow_render=True)
        # Rejected ingest must NEVER invalidate the previously committed legacy v1 set!
        assert sid1 in _available_render_sets(w)
        assert w.flow(p2_job1)["status"] == "planned"
    else:
        ext = w.render_ingest(ticket, key, "inbox_good", allow_render=True)
        assert ext["status"] == "completed" and ext["artifact_set_id"] != sid1
        # BOTH the legacy committed set and the new v2 external set must remain usable!
        assert set(_available_render_sets(w)) == {sid1, ext["artifact_set_id"]}
        assert w.flow(p2_job1)["status"] == "planned"


def test_legacy_v1_interrupted_upgrade_does_not_brick_rc2_render(tmp_path):
    """An abandoned legacy v1 set left by a killed older version must stay rejected before render, yet allow rc2 to render cleanly."""
    w, ticket, _ = fixture(tmp_path)
    plan = w.render_plan(ticket)
    key = plan["plan_id"]
    rec1 = w.render_run(ticket, key, allow_render=True)
    sid1 = rec1["artifact_set_id"]

    legacy_plan_id = "1" * 24
    _downgrade_run_to_legacy_v1(
        w,
        key,
        [sid1],
        last_completed_set=None,
        last_completed_exec=None,
        status="running",
        legacy_plan_id=legacy_plan_id,
    )
    assert _available_render_sets(w) == []
    p2_job = {
        "version": 1,
        "steps": [
            {"id": "p", "op": "patch", "ticket": ticket, "render_set": sid1, "audio_track": "mix"}
        ],
    }
    with pytest.raises(ValueError):
        w.flow(p2_job)

    # Fresh rc2 render under the new plan_id must cleanly adopt/upgrade the verified directory and commit.
    fresh_plan = w.render_plan(ticket)
    done = w.render_run(ticket, fresh_plan["plan_id"], allow_render=True)
    assert done["status"] == "completed" and done["artifact_set_id"] == sid1
    assert _available_render_sets(w) == [sid1]
    assert w.flow(p2_job)["status"] == "planned"


def test_cross_plan_abandoned_uncommitted_v2_set_recovered_by_repair_cache_plan(tmp_path):
    """An uncommitted v2 set abandoned by killed plan_A must not permanently block a new plan_B (e.g. --repair-cache), while an active lock on plan_A still blocks stealing."""
    w, ticket, _ = fixture(tmp_path)
    plan_a = w.render_plan(ticket)
    key_a = plan_a["plan_id"]
    ticket_path = tmp_path / "ticket.json"
    write_json(ticket_path, ticket)
    sig = tmp_path / "sig_cross.json"

    sid, dead_exec = _spawn_killed_render(w, ticket_path, key_a, "local", "before_receipt", sig)
    assert _available_render_sets(w) == []

    # Plan B uses repair_cache=True (different plan_id, identical target pixels -> identical set_id!).
    plan_b = w.render_plan(ticket, repair_cache=True)
    key_b = plan_b["plan_id"]
    assert key_b != key_a

    # Safety check: if plan_A still holds an active writer lock, plan_B must refuse to touch the directory!
    with render.exclusive_lock(w.workspace / "renders" / "runs" / key_a / "run.lock"):
        with pytest.raises(ValueError, match="active writer"):
            w.render_run(ticket, key_b, allow_render=True, repair_cache=True)

    # Once plan_A is not running, plan_B must cleanly adopt, commit, and bind its own execution_id!
    done_b = w.render_run(ticket, key_b, allow_render=True, retry=True, repair_cache=True)
    assert done_b["status"] == "completed" and done_b["artifact_set_id"] == sid
    assert done_b["execution_id"] != dead_exec
    assert _available_render_sets(w) == [sid]
    snap = {"steps": [{"op": "patch", "render_set": sid}]}
    linked = _linked_render_receipt(w, snap)
    assert (
        linked is not None
        and linked["plan_id"] == key_b
        and linked["execution_id"] == done_b["execution_id"]
    )


def test_multistep_flow_and_ingest_system_exit_boundaries(tmp_path, monkeypatch):
    """Multi-step Flow post-commit KeyboardInterrupt preserves step-01/step-02; ingest SystemExit before commit cleans up uncommitted files."""
    w, ticket, _ = fixture(tmp_path)
    plan = w.render_plan(ticket)
    key = plan["plan_id"]
    rec = w.render_run(ticket, key, allow_render=True)
    _make_inbox_from_set(w, plan, rec, "inbox_se", tint_19="#557799")

    # 1. SystemExit during external_ingest AFTER receipt write but BEFORE completed state save must clean up uncommitted receipt.
    real_write = render.write_json
    captured = {}

    def exit_before_state(path, obj):
        p = Path(path)
        if p.name == "receipt.json" and obj.get("status") == "completed":
            captured["receipt"] = p
            captured["set_id"] = obj["artifact_set_id"]
        if (
            p.name == "state.json"
            and isinstance(obj, dict)
            and obj.get("state", {}).get("status") == "completed"
        ):
            raise SystemExit(143)
        return real_write(path, obj)

    with monkeypatch.context() as ctx:
        ctx.setattr(render, "write_json", exit_before_state)
        with pytest.raises(SystemExit):
            w.render_ingest(ticket, key, "inbox_se", allow_render=True)

    assert captured["set_id"] not in _available_render_sets(w)
    assert not captured["receipt"].exists(), (
        "SystemExit before commit left uncommitted completed receipt.json"
    )
    assert w.render_status(key)["status"] == "running"
    recovered = w.render_ingest(ticket, key, "inbox_se", allow_render=True, retry=True)
    assert recovered["status"] == "completed"

    # 2. Multi-step Flow [audit, patch]: interrupt right after atomic save on step 1 (paused) and step 2 (completed) must preserve committed artifacts.
    job = {
        "version": 1,
        "steps": [
            {"id": "scan", "op": "audit"},
            {
                "id": "assemble",
                "op": "patch",
                "ticket": ticket,
                "render_set": rec["artifact_set_id"],
                "audio_track": "mix",
            },
        ],
    }
    fkey = w.flow(job)["plan_id"]
    real_flow_write = flow.write_json

    def interrupt_after_paused_save(path, obj):
        real_flow_write(path, obj)
        if Path(path).name == "state.json" and obj.get("state", {}).get("status") == "paused":
            raise KeyboardInterrupt("after paused save")

    with monkeypatch.context() as ctx:
        ctx.setattr(flow, "write_json", interrupt_after_paused_save)
        with pytest.raises(KeyboardInterrupt, match="after paused save"):
            w.flow(job, fkey, steps=1)

    paused = w.flow(job)
    assert paused["status"] == "paused" and paused["completed"] == 1
    assert (w.root / paused["steps"][0]["artifacts"]["receipt"]).is_file()

    def interrupt_after_done_save(path, obj):
        real_flow_write(path, obj)
        if Path(path).name == "state.json" and obj.get("state", {}).get("status") == "completed":
            raise SystemExit(143)

    with monkeypatch.context() as ctx:
        ctx.setattr(flow, "write_json", interrupt_after_done_save)
        with pytest.raises(SystemExit):
            w.flow(job, fkey, allow_patch=True)

    done = w.flow(job)
    assert done["status"] == "completed" and done["passed"] is True
    assert (w.root / done["steps"][1]["artifacts"]["revision.mkv"]).is_file()


def test_cross_version_legacy_set_hidden_from_available_sets_but_receipt_stays_readable(tmp_path):
    """A render_set built by an earlier engine version (0.7.2rc1) cannot patch under current audit_id and must not be offered by _available_render_sets, while its receipt and render_status stay read-only inspectable."""
    w, ticket, _ = fixture(tmp_path)
    plan = w.render_plan(ticket)
    key = plan["plan_id"]
    rec = w.render_run(ticket, key, allow_render=True)
    sid = rec["artifact_set_id"]

    legacy_plan_id = "2" * 24
    _downgrade_run_to_legacy_v1(
        w,
        key,
        [sid],
        last_completed_set=sid,
        last_completed_exec=rec["execution_id"],
        status="completed",
        legacy_plan_id=legacy_plan_id,
        engine="0.7.2rc1",
    )

    # Not offered as selectable patch input for current engine version:
    assert sid not in _available_render_sets(w)
    # Yet read-only audit/receipt/status inspection still works!
    st = w.render_status(legacy_plan_id)
    assert st["status"] == "completed" and st["last_completed_artifact_set_id"] == sid
    pub = render.published_set_receipt(w, sid)
    assert pub["engine"] == "0.7.2rc1" and pub["artifact_set_id"] == sid
    snap = {"steps": [{"op": "patch", "render_set": sid}]}
    linked = _linked_render_receipt(w, snap)
    assert linked is not None and linked["artifact_set_id"] == sid
