"""Fault-injection, hard-kill subprocess recovery, historical read-only inspection, and multi-ingest tests."""

from __future__ import annotations

import errno
import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from PIL import Image
from render_demo import fixture
from repair_demo import draw as legacy_draw

from vibefilm import flow, render
from vibefilm.flow_desk import _linked_render_receipt
from vibefilm.media import fingerprint, read_json, write_json
from vibefilm.workflow import Workflow


def _local_pass(folder: Path):
    w, ticket, _ = fixture(folder)
    plan = w.render_plan(ticket)
    first = w.render_run(ticket, plan["plan_id"], allow_render=True)
    job = {
        "version": 1,
        "steps": [
            {
                "id": "assemble",
                "op": "patch",
                "ticket": ticket,
                "render_set": first["artifact_set_id"],
                "audio_track": "mix",
            }
        ],
    }
    return w, plan, first, job


def _make_inbox_from_set(w: Workflow, plan: dict, receipt: dict, name: str = "inbox", *, tint_19=None):
    inbox = w.root / name
    inbox.mkdir(exist_ok=True)
    src_dir = (w.root / receipt["artifacts"]["render_set"]).parent
    for task in plan["tasks"]:
        fname = task["expected_file"]
        dest = inbox / fname
        if tint_19 is not None and task["frame"] == 19:
            with Image.open(src_dir / fname) as im:
                rgb = im.convert("RGB")
                rgb.paste(tint_19, (8, 8, 48, 36))
                rgb.save(dest)
        else:
            dest.write_bytes((src_dir / fname).read_bytes())
    return inbox


def _wait_for_file(path: Path, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for signal file {path}")


@pytest.mark.parametrize("mode", ["local", "external_ingest"])
@pytest.mark.parametrize("fail_target", ["receipt", "state", "persistent_full"])
def test_render_disk_full_on_receipt_or_state_write(tmp_path, monkeypatch, mode, fail_target):
    """ENOSPC while writing receipt.json or completed state.json must not publish an unacknowledged set or split-brain state."""
    w, ticket, _ = fixture(tmp_path)
    plan = w.render_plan(ticket)
    key = plan["plan_id"]

    prior_set_id = None
    if mode == "external_ingest":
        first = w.render_run(ticket, key, allow_render=True)
        prior_set_id = first["artifact_set_id"]
        _make_inbox_from_set(w, plan, first, "inbox", tint_19="#2266aa")

    sets_root = w.workspace / "renders/sets"
    before_sets = set(sets_root.glob("*/manifest.json")) if sets_root.exists() else set()

    real_write_json = render.write_json
    triggered = []

    def enospc_write_json(path, obj):
        p = Path(path)
        if fail_target == "receipt" and p.name == "receipt.json" and obj.get("status") == "completed":
            triggered.append("receipt")
            raise OSError(errno.ENOSPC, "No space left on device")
        if (
            fail_target == "state"
            and p.name == "state.json"
            and isinstance(obj, dict)
            and isinstance(obj.get("state"), dict)
            and obj["state"].get("status") == "completed"
        ):
            triggered.append("state")
            raise OSError(errno.ENOSPC, "No space left on device")
        if fail_target == "persistent_full" and (
            p.name == "receipt.json"
            or (
                p.name == "state.json"
                and isinstance(obj, dict)
                and isinstance(obj.get("state"), dict)
                and obj["state"].get("status") in ("completed", "failed")
            )
        ):
            triggered.append(p.name)
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write_json(path, obj)

    with monkeypatch.context() as ctx:
        ctx.setattr(render, "write_json", enospc_write_json)
        with pytest.raises(OSError) as exc_info:
            if mode == "local":
                w.render_run(ticket, key, allow_render=True)
            else:
                w.render_ingest(ticket, key, "inbox", allow_render=True)
        assert exc_info.value.errno == errno.ENOSPC

    assert triggered, "Disk-full fault injection must actually fire"

    after_sets = set(sets_root.glob("*/manifest.json")) if sets_root.exists() else set()
    new_sets = after_sets - before_sets
    usable_new_sets = []
    for manifest_path in new_sets:
        job = {
            "version": 1,
            "steps": [
                {
                    "id": "p",
                    "op": "patch",
                    "ticket": ticket,
                    "render_set": manifest_path.parent.name,
                    "audio_track": "mix",
                }
            ],
        }
        try:
            pf = w.flow(job)
            if pf["status"] == "planned":
                usable_new_sets.append(manifest_path.parent.name)
        except ValueError:
            continue

    assert not usable_new_sets, (
        f"ENOSPC on {mode} {fail_target} write left a newly published set usable for patch: {usable_new_sets}"
    )

    st = w.render_status(key)
    assert st["status"] in ("failed", "running")
    assert st["artifact_set_id"] is None
    assert st["last_completed_artifact_set_id"] == prior_set_id
    # Latest execution receipt must NOT falsely claim completed while status is failed/running.
    if st["receipt"] is not None:
        assert st["receipt"]["status"] != "completed"

    # Retrying without retry=True must be refused when local failed or status is running.
    if mode == "local" or st["status"] == "running":
        with pytest.raises(ValueError, match="retry"):
            if mode == "local":
                w.render_run(ticket, key, allow_render=True, retry=False)
            else:
                w.render_ingest(ticket, key, "inbox", allow_render=True, retry=False)

    # Once disk space returns, retry=True must recover cleanly.
    if mode == "local":
        recovered = w.render_run(ticket, key, allow_render=True, retry=True)
        assert recovered["status"] == "completed"
        assert recovered["summary"]["cache_hits"] == 14
        assert recovered["summary"]["rendered_frames"] == 0
    else:
        recovered = w.render_ingest(ticket, key, "inbox", allow_render=True, retry=True)
        assert recovered["status"] == "completed"
        assert recovered["artifact_set_id"] != prior_set_id

    st_ok = w.render_status(key)
    assert st_ok["status"] == "completed"
    assert st_ok["artifact_set_id"] == recovered["artifact_set_id"]


def test_warm_rerun_disk_full_never_deletes_preexisting_artifact_set(tmp_path, monkeypatch):
    """If a warm rerun hits ENOSPC on receipt/state write, rollback must preserve the already-committed artifact set."""
    w, plan, first, job = _local_pass(tmp_path)
    key = plan["plan_id"]
    first_set_dir = (w.root / first["artifacts"]["render_set"]).parent
    assert first_set_dir.is_dir()

    real_write_json = render.write_json

    def fail_completed_state(path, obj):
        p = Path(path)
        if (
            p.name == "state.json"
            and isinstance(obj, dict)
            and isinstance(obj.get("state"), dict)
            and obj["state"].get("status") == "completed"
        ):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write_json(path, obj)

    with monkeypatch.context() as ctx:
        ctx.setattr(render, "write_json", fail_completed_state)
        with pytest.raises(OSError) as exc_info:
            w.render_run(plan["ticket"], key, allow_render=True)
        assert exc_info.value.errno == errno.ENOSPC

    # The pre-existing committed artifact set must remain intact and usable!
    assert (first_set_dir / "manifest.json").is_file()
    assert w.flow(job)["status"] == "planned"
    st = w.render_status(key)
    assert st["status"] == "failed"
    assert st["last_completed_artifact_set_id"] == first["artifact_set_id"]
    # Latest failed attempt must not leave a falsely completed receipt.
    assert st["receipt"] is None or st["receipt"]["status"] == "failed"
    recovered = w.render_run(plan["ticket"], key, allow_render=True, retry=True)
    assert (
        recovered["status"] == "completed" and recovered["artifact_set_id"] == first["artifact_set_id"]
    )


@pytest.mark.parametrize("fail_target", ["step_receipt", "completed_state", "persistent_full"])
def test_flow_patch_disk_full_on_receipt_or_state_write_recovers_on_retry(
    tmp_path, monkeypatch, fail_target
):
    """ENOSPC when writing step-01.json or completed state.json after patch must not leave an orphan revision or brick --retry."""
    w, _, _, job = _local_pass(tmp_path)
    key = w.flow(job)["plan_id"]
    real_write_json = flow.write_json
    triggered = []

    def enospc_flow_write(path, obj):
        p = Path(path)
        if fail_target == "step_receipt" and p.name == "step-01.json":
            triggered.append("step_receipt")
            raise OSError(errno.ENOSPC, "No space left on device")
        if (
            fail_target == "completed_state"
            and p.name == "state.json"
            and isinstance(obj, dict)
            and isinstance(obj.get("state"), dict)
            and obj["state"].get("status") == "completed"
        ):
            triggered.append("completed_state")
            raise OSError(errno.ENOSPC, "No space left on device")
        if fail_target == "persistent_full" and (
            p.name == "step-01.json"
            or (
                p.name == "state.json"
                and isinstance(obj, dict)
                and isinstance(obj.get("state"), dict)
                and obj["state"].get("status") in ("completed", "failed")
            )
        ):
            triggered.append(p.name)
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write_json(path, obj)

    with monkeypatch.context() as ctx:
        ctx.setattr(flow, "write_json", enospc_flow_write)
        try:
            res = w.flow(job, key, allow_patch=True)
        except OSError as exc:
            assert exc.errno == errno.ENOSPC
            res = None

    assert triggered, "Disk-full injection in flow.write_json must fire"
    if res is not None:
        assert res["status"] == "failed" and res["completed"] == 0 and res.get("passed") is not True

    revisions_after_fail = list(w.workspace.rglob("revision-*.mkv"))
    assert not revisions_after_fail, (
        f"ENOSPC on flow {fail_target} write left an uncommitted revision on disk: {revisions_after_fail}"
    )

    inspected = w.flow(job)
    assert inspected["status"] in ("failed", "running") and inspected["completed"] == 0

    with pytest.raises(ValueError, match="retry"):
        w.flow(job, key, allow_patch=True, retry=False)

    # After disk space returns, retry=True must succeed cleanly instead of failing with 'Revision destination already exists'.
    recovered = w.flow(job, key, allow_patch=True, retry=True)
    assert recovered["status"] == "completed" and recovered["passed"] is True
    rev_path = w.root / recovered["steps"][0]["artifacts"]["revision.mkv"]
    assert rev_path.is_file()
    assert len(list(w.workspace.rglob("revision-*.mkv"))) == 1


def test_hard_kill_subprocess_render_and_ingest_recovery(tmp_path):
    """Real OS process termination (proc.kill / TerminateProcess) mid-render and mid-ingest releases locks and recovers via --retry."""
    w, ticket, _ = fixture(tmp_path)
    plan = w.render_plan(ticket)
    key = plan["plan_id"]
    ticket_path = tmp_path / "ticket.json"
    write_json(ticket_path, ticket)
    examples_dir = Path(__file__).resolve().parents[1] / "examples"

    # 1. Hard-kill mid-local render after 3 frames have been atomically cached.
    ready_local = tmp_path / "ready_local.flag"
    local_worker = textwrap.dedent(
        f"""
        import sys, time
        from pathlib import Path
        sys.path.insert(0, {str(examples_dir)!r})
        from ridgeline_renderer import ridgeline_adapter
        from vibefilm.media import read_json
        from vibefilm.renderers import PillowAdapter, default_registry
        from vibefilm.workflow import Workflow

        base = ridgeline_adapter()
        seen = []
        def slow_on_fourth(req):
            seen.append(req.frame)
            if len(seen) == 4:
                Path({str(ready_local)!r}).write_text("ready", encoding="utf-8")
                time.sleep(60)
            return base.render_frame(req)

        reg = default_registry()
        reg.register(PillowAdapter(
            id="pillow-ridgeline",
            version="1.0.0",
            draw=slow_on_fourth,
            param_model=base.param_model,
            sources=("ridgeline",),
        ))
        w = Workflow(Path({str(w.project)!r}), renderers=reg)
        w.render_run(read_json(Path({str(ticket_path)!r})), {key!r}, allow_render=True)
        """
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", local_worker],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_file(ready_local)
        proc.kill()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    st = w.render_status(key)
    assert st["status"] == "running"
    assert st["artifact_set_id"] is None
    assert len(st["state"]["completed_frames"]) == 3
    assert not list((w.workspace / "renders/sets").glob("*/manifest.json"))

    with pytest.raises(ValueError, match="retry"):
        w.render_run(ticket, key, allow_render=True, retry=False)

    recovered = w.render_run(ticket, key, allow_render=True, retry=True)
    assert recovered["status"] == "completed"
    assert recovered["summary"]["cache_hits"] == 3
    assert recovered["summary"]["rendered_frames"] == 11
    for n in (19, 33, 73):
        p = (w.root / recovered["artifacts"]["render_set"]).parent / f"{n:08d}.png"
        with Image.open(p) as im:
            assert im.convert("RGB").tobytes() == legacy_draw(n).convert("RGB").tobytes()

    # 2. Hard-kill mid-external ingest during validation; prior local success must remain preserved.
    _make_inbox_from_set(w, plan, recovered, "inbox", tint_19="#3377bb")
    ready_ingest = tmp_path / "ready_ingest.flag"
    ingest_worker = textwrap.dedent(
        f"""
        import sys, time
        from pathlib import Path
        sys.path.insert(0, {str(examples_dir)!r})
        from ridgeline_renderer import ridgeline_registry
        from vibefilm import render as rmod
        from vibefilm.media import read_json
        from vibefilm.workflow import Workflow

        orig = rmod.validate_png_bytes
        def hang_at_33(raw, width, height, label="frame"):
            if label == "ingest:#33":
                Path({str(ready_ingest)!r}).write_text("ready", encoding="utf-8")
                time.sleep(60)
            return orig(raw, width, height, label)

        rmod.validate_png_bytes = hang_at_33
        w = Workflow(Path({str(w.project)!r}), renderers=ridgeline_registry())
        w.render_ingest(read_json(Path({str(ticket_path)!r})), {key!r}, "inbox", allow_render=True)
        """
    )
    proc2 = subprocess.Popen(
        [sys.executable, "-c", ingest_worker],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_file(ready_ingest)
        proc2.kill()
        proc2.wait(timeout=10)
    finally:
        if proc2.poll() is None:
            proc2.kill()
            proc2.wait(timeout=10)

    st_ing = w.render_status(key)
    assert st_ing["status"] == "running"
    assert st_ing["mode"] == "external_ingest"
    assert st_ing["last_completed_artifact_set_id"] == recovered["artifact_set_id"]

    with pytest.raises(ValueError, match="retry"):
        w.render_ingest(ticket, key, "inbox", allow_render=True, retry=False)

    done_ing = w.render_ingest(ticket, key, "inbox", allow_render=True, retry=True)
    assert done_ing["status"] == "completed"
    assert done_ing["artifact_set_id"] != recovered["artifact_set_id"]


@pytest.mark.parametrize("kill_point", ["mid_encode", "post_rename_before_state"])
def test_hard_kill_subprocess_flow_patch_recovery(tmp_path, kill_point):
    """Real OS process termination during patch (mid-encode OR right after draft.rename) recovers via --retry without overwriting tampered files."""
    w, _, _, job = _local_pass(tmp_path)
    key = w.flow(job)["plan_id"]
    job_path = tmp_path / "phase2.flow.json"
    write_json(job_path, job)
    examples_dir = Path(__file__).resolve().parents[1] / "examples"
    ready = tmp_path / f"ready_{kill_point}.flag"

    if kill_point == "mid_encode":
        hook = textwrap.dedent(
            f"""
            from vibefilm import patch as pmod
            orig_rf = pmod.read_frame
            def hang_encode(wf, n, **kw):
                if n == 33:
                    Path({str(ready)!r}).write_text("ready", encoding="utf-8")
                    time.sleep(60)
                return orig_rf(wf, n, **kw)
            pmod.read_frame = hang_encode
            """
        )
    else:
        hook = textwrap.dedent(
            f"""
            from vibefilm import flow as fmod
            orig_wj = fmod.write_json
            def hang_before_receipt(path, obj):
                if Path(path).name == "step-01.json":
                    Path({str(ready)!r}).write_text("ready", encoding="utf-8")
                    time.sleep(60)
                return orig_wj(path, obj)
            fmod.write_json = hang_before_receipt
            """
        )

    worker = (
        textwrap.dedent(
            f"""
        import sys, time
        from pathlib import Path
        sys.path.insert(0, {str(examples_dir)!r})
        from ridgeline_renderer import ridgeline_registry
        from vibefilm.media import read_json
        from vibefilm.workflow import Workflow
        """
        )
        + hook
        + textwrap.dedent(
            f"""
        w = Workflow(Path({str(w.project)!r}), renderers=ridgeline_registry())
        w.flow(read_json(Path({str(job_path)!r})), {key!r}, allow_patch=True)
        """
        )
    )

    proc = subprocess.Popen(
        [sys.executable, "-c", worker],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_file(ready)
        proc.kill()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    inspected = w.flow(job)
    assert inspected["status"] == "running" and inspected["completed"] == 0

    with pytest.raises(ValueError, match="retry"):
        w.flow(job, key, allow_patch=True, retry=False)

    if kill_point == "post_rename_before_state":
        # Verify the hard kill actually occurred after draft.rename(final) while state stayed running.
        orphans = list((w.workspace / "flows" / key).glob("revision-*.mkv"))
        assert len(orphans) == 1
        orphan_path = orphans[0]
        orphan_sha = fingerprint(orphan_path)

    recovered = w.flow(job, key, allow_patch=True, retry=True)
    assert recovered["status"] == "completed" and recovered["passed"] is True
    rev_path = w.root / recovered["steps"][0]["artifacts"]["revision.mkv"]
    assert rev_path.is_file()
    assert (
        fingerprint(rev_path)
        == read_json(w.root / recovered["steps"][0]["artifacts"]["receipt"])["reference"]
    )
    if kill_point == "post_rename_before_state":
        # Crash recovery never overwrites an existing file; the committed checkpoint points to its own verified revision.
        assert fingerprint(orphan_path) == orphan_sha


def test_historical_published_revision_readonly_after_dependency_change_without_reauth(tmp_path):
    """After declared dependencies & project render config change, old revisions stay read-only inspectable while old patch approvals stay blocked."""
    w, plan1, render1, p2_job = _local_pass(tmp_path)
    p2_key1 = w.flow(p2_job)["plan_id"]
    done1 = w.flow(p2_job, p2_key1, allow_patch=True, desk=True)
    assert done1["status"] == "completed" and done1["passed"] is True

    rev1_rel = done1["steps"][0]["artifacts"]["revision.mkv"]
    rev1_path = w.root / rev1_rel
    rev1_sha = fingerprint(rev1_path)
    desk1_path = w.root / done1["desk"]
    desk1_html = desk1_path.read_text("utf-8")

    # Mutate BOTH declared dependency file AND vibefilm.json render parameters for Round 2.
    look = tmp_path / "scenes/night_look.json"
    write_json(look, read_json(look) | {"cabin": "#d93b2b"})
    cfg = read_json(w.project)
    cfg["render"]["shots"]["night"]["params"]["star_count"] = 72
    write_json(w.project, cfg)

    # 1. Old Phase-2 job MUST NOT silently re-plan or re-authorize against the stale render_set.
    with pytest.raises(ValueError, match="stale"):
        w.flow(p2_job)
    with pytest.raises(ValueError, match="stale"):
        w.flow(p2_job, p2_key1, allow_patch=True)

    # Even opting in via allow_stale_render_set cannot reuse old_p2_key1!
    stale_opt_in = {
        "version": 1,
        "steps": [p2_job["steps"][0] | {"allow_stale_render_set": True}],
    }
    with pytest.raises(ValueError, match="Plan changed"):
        w.flow(stale_opt_in, p2_key1, allow_patch=True)

    # Historical revision file must remain completely untouched.
    assert fingerprint(rev1_path) == rev1_sha
    assert len(list(w.workspace.rglob("revision-*.mkv"))) == 1

    # 2. Historical render_status remains readable read-only.
    old_st = w.render_status(plan1["plan_id"])
    assert old_st["status"] == "completed"
    assert old_st["artifact_set_id"] == render1["artifact_set_id"]
    assert old_st["receipt"]["status"] == "completed"

    # 3. Historical published revision remains read-only inspectable via Workflow (verify / review / audit / standalone).
    ro_proj = tmp_path / "inspect_historical.vibefilm.json"
    ro_cfg = read_json(w.project) | {"reference": rev1_rel}
    ro_cfg["defaults"] = ro_cfg.get("defaults", {}) | {"compare": "time"}
    write_json(ro_proj, ro_cfg)
    w_ro = Workflow(ro_proj)
    v_res = w_ro.verify(plan1["ticket"])
    assert v_res["passed"] is True
    assert v_res["protected_frames"] == 106
    assert v_res["unexpected_count"] == 0
    rev_review = w_ro.review({"frame": 73, "radius": 1})
    assert rev_review["comparable"] is True
    aud_cmp = w_ro.audit(report=True, compare=True)
    assert aud_cmp["reference"] == rev1_sha

    # Standalone inspection opening the historical revision directly as primary video.
    standalone_proj = tmp_path / "standalone_historical.vibefilm.json"
    write_json(standalone_proj, {"version": 1, "video": rev1_rel, "title": "Historical Rev1"})
    w_standalone = Workflow(standalone_proj)
    summary = w_standalone.summary()
    assert summary["frames"] == 120
    assert len(summary["audio"]) == 1
    assert w_standalone.locate(73)["frame"] == 73

    # Exported offline workbench HTML remains self-contained and valid.
    payload = json.loads(desk1_html.split('id="payload">', 1)[1].split("</script>", 1)[0])
    assert payload["snapshot"]["passed"] is True
    assert payload["linkedRender"]["artifact_set_id"] == render1["artifact_set_id"]

    # 4. Round 2 still runs cleanly with 1 redraw (#73) and publishes an independent second revision.
    plan2 = w.render_plan(plan1["ticket"])
    assert plan2["plan_id"] != plan1["plan_id"]
    assert plan2["budget"]["render_frames"] == 1
    render2 = w.render_run(plan1["ticket"], plan2["plan_id"], allow_render=True)
    assert render2["summary"]["rendered_frame_numbers"] == [73]
    p2_job2 = {
        "version": 1,
        "steps": [p2_job["steps"][0] | {"render_set": render2["artifact_set_id"]}],
    }
    p2_key2 = w.flow(p2_job2)["plan_id"]
    done2 = w.flow(p2_job2, p2_key2, allow_patch=True)
    assert done2["passed"] is True
    assert fingerprint(rev1_path) == rev1_sha
    assert len(list(w.workspace.rglob("revision-*.mkv"))) == 2


def test_multiple_consecutive_ingests_isolation_and_desk_linkage(tmp_path):
    """Repeated external ingests (valid #1, valid #2, rejected #3) stay isolated from local cache and keep exact receipt linkage."""
    w, plan, local1, job = _local_pass(tmp_path)
    key = plan["plan_id"]

    _make_inbox_from_set(w, plan, local1, "inbox_a", tint_19="#1e88e5")
    ext1 = w.render_ingest(plan["ticket"], key, "inbox_a", allow_render=True)
    assert ext1["status"] == "completed"
    assert ext1["artifact_set_id"] != local1["artifact_set_id"]

    _make_inbox_from_set(w, plan, local1, "inbox_b", tint_19="#43a047")
    ext2 = w.render_ingest(plan["ticket"], key, "inbox_b", allow_render=True)
    assert ext2["status"] == "completed"
    assert ext2["artifact_set_id"] not in (local1["artifact_set_id"], ext1["artifact_set_id"])

    inbox_bad = _make_inbox_from_set(w, plan, local1, "inbox_bad", tint_19="#e53935")
    Image.new("RGB", (40, 40), "magenta").save(inbox_bad / "00000073.png")
    with pytest.raises(ValueError):
        w.render_ingest(plan["ticket"], key, "inbox_bad", allow_render=True)

    st_after_bad = w.render_status(key)
    assert st_after_bad["status"] == "failed"
    assert st_after_bad["last_completed_artifact_set_id"] == ext2["artifact_set_id"]

    # Local rerun must reuse ONLY trusted local cache (14 hits, 0 rendered) with original #19 pixels.
    local2 = w.render_run(plan["ticket"], key, allow_render=True)
    assert local2["summary"]["cache_hits"] == 14
    assert local2["summary"]["rendered_frames"] == 0
    assert local2["artifact_set_id"] == local1["artifact_set_id"]
    p19 = (w.root / local2["artifacts"]["render_set"]).parent / "00000019.png"
    with Image.open(p19) as im:
        assert im.convert("RGB").tobytes() == legacy_draw(19).convert("RGB").tobytes()

    # Exact receipt linkage in flow_desk for each distinct artifact set (no cross-substitution!).
    for expected in (local1, ext1, ext2):
        snap = {
            "steps": [
                {
                    "id": "assemble",
                    "op": "patch",
                    "render_set": expected["artifact_set_id"],
                }
            ]
        }
        linked = _linked_render_receipt(w, snap)
        assert linked is not None
        assert linked["artifact_set_id"] == expected["artifact_set_id"]
        assert linked["execution_id"] == expected["execution_id"]
