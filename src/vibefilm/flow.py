"""Ordered, resumable, local review steps. The recipe is data, never a command line."""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import av
import PIL

from . import __version__, audit, patch, render, repair, sound
from .media import digest, fingerprint, folder, read_json, write_json
from .packet import run as run_packet
from .spec import Flow, RenderRequest, Span


def cost(w, s):
    info = dict(id=s.id, op=s.op, images=0, pixels=0, audio_bytes=0)
    if s.op == "review":
        p = w.plan(s.selection)
        info.update(
            images=p["count"] + p["reference_images"],
            first=p["first"],
            last=p["last"],
            focus=p["focus"],
            run_id=p["run_id"],
            pixels=p["pixels"],
            audio_bytes=p["audio_bytes"],
        )
    elif s.op == "packet":
        p = run_packet(w, s.request, None)
        info.update(
            images=p["count"],
            pixels=p["pixels"],
            audio_bytes=p["audio_bytes"],
            focus=p["focus"],
            first=p["first"],
            last=p["last"],
            packet_id=p["plan_id"],
            frames=p["frames"],
            question=p["question"],
            max_bytes=p["max_bytes"],
            audio_window=p["audio_window"],
            clipped=p["clipped"],
            tracks=p["tracks"],
        )
    elif s.op == "audit":
        a = w.audit(s.offset, s.limit, s.kind)
        info["candidates"] = a["total"]
        if s.compare:
            a["reference"] = repair.revision(w).sha
            info["reference"] = a["reference"]
        if s.report:
            _, _, info["images"], info["pixels"] = audit.preview_cost(w, a)
    elif s.op in ("sound", "sound_verify"):
        if s.op == "sound":
            span = Span(start=s.start, end=w.video.n if s.end is None else s.end)
            a, b = sound.load_pair(w, s.track, s.against, span, s.report)
            if s.report:
                info["audio_bytes"] = a.pcm.nbytes + (b.pcm.nbytes if b else 0)
        else:
            a, b = sound.verification_pair(w, s.ticket, s.against)
            span = s.ticket.window
        info.update(window=span.model_dump(), sound_id=a.key, against_id=b.key if b else None)
    elif s.op == "verify":
        info.update(
            contract=w.repair_plan(s.ticket)["plan_id"],
            reference=repair.revision(w).sha,
            check_frames=w.video.n,
        )
    elif s.op == "render":
        req = RenderRequest(version=1, ticket=s.ticket, shots=s.shots, repair_cache=s.repair_cache)
        p = render.plan(w, req)
        info.update(
            images=p["budget"]["requested_frames"],
            pixels=p["budget"]["requested_pixels"],
            contract=p["repair_plan_id"],
            render_plan_id=p["plan_id"],
            allowed_frames=p["allowed_frames"],
            protected_frames=p["protected_frames"],
            protected_neighbors=p["protected_neighbors"],
            cache_hits=p["budget"]["cache_hit_frames"],
            to_render=p["budget"]["render_frames"],
            corrupt_cache_frames=p["budget"]["corrupt_cache_frames"],
            bypass_cache_frames=p["budget"]["bypass_cache_frames"],
            can_execute=p["can_execute"],
            can_export_manifest=p["can_export_manifest"],
            shots=p["shots"],
            blockers=p["blockers"],
            corrupt_frames=p["corrupt_frames"],
            next_action=p["next_action"],
            requires_local_render_approval=True,
        )
    elif s.op == "patch":
        contract, frames, clip = patch.inputs(
            w, s.ticket, s.audio_track, s.render_set, allow_stale_render_set=s.allow_stale_render_set
        )
        dep_hashes = None
        if s.render_set is not None:
            _, _, dep_hashes = render.load_artifact_set(
                w, s.render_set, contract, allow_stale=s.allow_stale_render_set
            )
        if clip is not None:
            info.update(audio=patch.audio_info(clip), audio_bytes=clip.pcm.nbytes)
        info.update(
            contract=contract["plan_id"],
            patch_digest=patch.signature(
                frames, clip, s.render_set, dep_hashes, s.allow_stale_render_set
            ),
            replacements=len(frames),
            protected_frames=contract["protected_frames"],
            check_frames=w.video.n,
            adapter="png-ffv1",
            requires_local_approval=True,
        )
        if s.render_set is not None:
            info["render_set"] = s.render_set
            info["render_set_dependencies"] = dep_hashes
            if s.allow_stale_render_set:
                info["allow_stale_render_set"] = True
    return info


def _step_identity(item):
    if item["op"] != "render":
        return item
    # Bind immutable inputs and render_plan_id (not transient cache hit/miss counts) so a Flow plan_id
    # stays stable across cold -> running -> retry -> completed while changing on any input/param change.
    keys = (
        "id",
        "op",
        "images",
        "pixels",
        "audio_bytes",
        "contract",
        "render_plan_id",
        "allowed_frames",
        "protected_frames",
        "protected_neighbors",
        "requires_local_render_approval",
    )
    return {k: item[k] for k in keys}


def preflight(w, spec):
    items = [cost(w, s) for s in spec.steps]
    totals = {k: sum(x[k] for x in items) for k in ("images", "pixels", "audio_bytes")}
    for k, n in totals.items():
        if n > getattr(spec, "max_" + k):
            raise ValueError(f"Flow budget exceeded: {n} {k}")
    identity = [
        __version__,
        av.__version__,
        PIL.__version__,
        w.video.sha,
        w.timeline_digest,
        w.subtitle_digest,
        w.config.model_dump(exclude_unset=True),
        spec.model_dump(),
        [_step_identity(item) for item in items],
    ]
    return dict(
        version=1,
        engine=__version__,
        name=spec.name,
        source=w.video.sha,
        plan_id=digest(identity)[:24],
        cost=totals,
        steps=items,
    )


def execute(w, s, info, directory, *, retry=False):
    if s.op == "packet":
        return run_packet(w, s.request, info["packet_id"])
    if s.op == "audit":
        return w.audit(s.offset, s.limit, s.kind, s.report, s.compare)
    if s.op == "review":
        return w.review(s.selection)
    if s.op == "sound":
        return w.sound_audit(s.track, s.start, s.end, s.against, s.report)
    if s.op == "verify":
        return w.verify(s.ticket)
    if s.op == "sound_verify":
        return w.sound_verify(s.ticket, s.against)
    if s.op == "render":
        req = RenderRequest(version=1, ticket=s.ticket, shots=s.shots, repair_cache=s.repair_cache)
        return render.execute(w, req, info["render_plan_id"], allow_render=True, retry=retry)
    if s.op == "patch":
        return patch.render(
            w,
            s.ticket,
            info["patch_digest"],
            directory,
            s.audio_track,
            s.render_set,
            allow_stale_render_set=s.allow_stale_render_set,
        )
    raise ValueError("Unknown operation")


@contextmanager
def exclusive(directory):
    """Local filesystem lock released even if the process dies mid-step."""
    path = directory / "run.lock"
    if path.is_symlink():
        raise ValueError("Linked flow lock")
    with path.open("a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise ValueError("This flow already has an active writer") from e
        yield


def stamped(w, relative):
    path = w.root / relative
    if not path.is_relative_to(w.workspace) or path.resolve() != path or not path.is_file():
        raise ValueError("Missing or linked flow artifact")
    return fingerprint(path)


def inventory(w, artifacts):
    hashes = {name: stamped(w, name) for name in artifacts.values()}
    if "manifest.json" in artifacts:
        path = Path(artifacts["manifest.json"])
        manifest = read_json(w.root / path)
        for name in manifest["hashes"]:
            ref = (path.parent / name).as_posix()
            hashes[ref] = stamped(w, ref)
    if "render_set" in artifacts:
        path = Path(artifacts["render_set"])
        manifest = read_json(w.root / path)
        for entry in manifest["frames"].values():
            ref = (path.parent / entry["file"]).as_posix()
            hashes[ref] = stamped(w, ref)
    return digest(hashes)


def save(path, state):
    state["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    write_json(path, dict(state=state, checksum=digest(state)))


def restore(w, path, plan):
    if path.is_symlink():
        raise ValueError("Linked flow state")
    if not path.exists():
        return dict(plan_id=plan["plan_id"], status="planned", done=[], attempts=0, updated=None)
    packet = read_json(path)
    if (
        not isinstance(packet, dict)
        or not isinstance(packet.get("state"), dict)
        or digest(packet["state"]) != packet.get("checksum")
    ):
        raise ValueError("Damaged flow state; keep it for inspection and start a new named plan")
    state = packet["state"]
    if state["plan_id"] != plan["plan_id"] or len(state["done"]) > len(plan["steps"]):
        raise ValueError("Wrong plan in checkpoint")
    for step, record in zip(plan["steps"], state["done"]):
        if record["id"] != step["id"] or inventory(w, record["artifacts"]) != record["checksum"]:
            raise ValueError(
                "Flow artifacts changed since checkpoint; inspect the run before continuing"
            )
    return state


def advance(w, spec, plan, directory, state, steps, retry, allow_patch, allow_render):
    path = directory / "state.json"
    if state["status"] in ("completed", "rejected"):
        return
    if state["status"] in ("running", "failed") and not retry:
        raise ValueError("Interrupted or failed step; inspect status, then use --retry")
    start = len(state["done"])
    for i in range(start, min(len(spec.steps), start + steps)):
        step = spec.steps[i]
        info = plan["steps"][i]
        if step.op == "render" and not allow_render:
            state.update(status="awaiting_render_approval")
            save(path, state)
            return
        if step.op == "patch" and not allow_patch:
            state.update(status="awaiting_approval")
            save(path, state)
            return
        state.pop("error", None)
        state.update(status="running", attempts=state["attempts"] + 1)
        save(path, state)
        next_state = None
        created_revision: Path | None = None
        receipt_written: Path | None = None
        try:
            w.video.unchanged()
            if step.op == "render":
                result = execute(w, step, info, directory, retry=retry)
            else:
                result = execute(w, step, info, directory)
            if step.op == "patch":
                rev_rel = result.get("artifacts", {}).get("revision.mkv")
                if rev_rel:
                    created_revision = w.root / rev_rel
            if step.op == "review" and result["run_id"] != info["run_id"]:
                raise ValueError("Review inputs changed")
            if step.op in ("sound", "sound_verify"):
                against = (
                    result.get("revision_id")
                    if step.op == "sound_verify"
                    else next((t["sound_id"] for t in result["tracks"][1:]), None)
                )
                if result["sound_id"] != info["sound_id"] or against != info["against_id"]:
                    raise ValueError("Audio inputs changed")
            w.video.unchanged()
            receipt = directory / f"step-{i + 1:02}.json"
            write_json(receipt, result)
            receipt_written = receipt
            raw_artifacts = result.get("artifacts", {})
            if step.op == "render":
                # Bind only immutable per-execution render artifacts so Flow checkpoints verify PNG
                # and manifest tampering without colliding with later warm runs or status pointers.
                bound = {}
                if "render_manifest.json" in raw_artifacts:
                    bound["render_manifest.json"] = raw_artifacts["render_manifest.json"]
                if "render_set" in raw_artifacts:
                    bound["render_set"] = raw_artifacts["render_set"]
                if "receipt.json" in raw_artifacts:
                    bound["render_receipt"] = raw_artifacts["receipt.json"]
                raw_artifacts = bound
            artifacts = {
                **raw_artifacts,
                "receipt": receipt.relative_to(w.root).as_posix(),
            }
            facts = {
                k: result[k]
                for k in (
                    "count",
                    "counts",
                    "checked_frames",
                    "protected_frames",
                    "checked_samples",
                    "audio",
                    "zip_bytes",
                    "protected_samples",
                    "unexpected_count",
                    "remaining_count",
                    "replaced_frames",
                    "render_set",
                    "allow_stale_render_set",
                    "artifact_set_id",
                    "execution_id",
                    "provenance",
                    "summary",
                    "shots",
                    "invocations",
                    "next_action",
                    "mode",
                    "targets",
                    "passed",
                    "delay",
                )
                if k in result
            }
            if step.op == "sound":
                facts["counts"] = [t["counts"] for t in result["tracks"]]
            record = dict(id=step.id, facts=facts, artifacts=artifacts, checksum=inventory(w, artifacts))
            next_done = [*state["done"], record]
            next_status = (
                "rejected"
                if result.get("passed") is False
                else "completed"
                if i + 1 == len(spec.steps)
                else "paused"
            )
            next_state = state | {"done": next_done, "status": next_status}
            save(path, next_state)
            state.clear()
            state.update(next_state)
        except BaseException as e:
            # Never delete the referenced revision after an atomic checkpoint succeeded.
            if next_state is not None and restore(w, path, plan) == next_state:
                raise
            if created_revision is not None:
                created_revision.unlink(missing_ok=True)
            if receipt_written is not None:
                receipt_written.unlink(missing_ok=True)
            if not isinstance(e, Exception):
                raise
            state.update(
                status="failed",
                error={"step": step.id, "message": str(e)[:400], "type": type(e).__name__},
            )
            try:
                save(path, state)
            except OSError:
                raise e from None
            return
        if state["status"] == "rejected":
            return


def snapshot(w, spec, plan, state, path):
    done = state["done"]
    items = []
    for i, info in enumerate(plan["steps"]):
        item = info.copy()
        if i < len(done):
            item.update({k: done[i][k] for k in ("facts", "artifacts")})
            item["status"] = "rejected" if item["facts"].get("passed") is False else "completed"
        else:
            item["status"] = (
                state["status"]
                if i == len(done)
                and state["status"]
                in ("failed", "running", "awaiting_approval", "awaiting_render_approval")
                else "pending"
            )
        items.append(item)
    complete = state["status"] == "completed"
    verified = any("passed" in row["facts"] for row in done)
    return plan | dict(
        steps=items,
        status=state["status"],
        completed=sum(it["status"] == "completed" for it in items),
        attempts=state["attempts"],
        updated=state["updated"],
        error=state.get("error"),
        next_step=spec.steps[len(done)].id
        if len(done) < len(items) and state["status"] != "rejected"
        else None,
        passed=False if state["status"] == "rejected" else True if complete and verified else None,
        checkpoint=path.relative_to(w.root).as_posix() if path.exists() else None,
    )


def run(w, job, expected_plan, *, steps, retry, allow_patch, allow_render=False, desk):
    spec = Flow.model_validate(job)
    if steps is not None and (type(steps) is not int or not 1 <= steps <= 12):
        raise ValueError("Choose 1..12 steps to run")
    if any(type(x) is not bool for x in (retry, allow_patch, allow_render, desk)):
        raise ValueError("Flow flags must be boolean")
    if expected_plan is None and (steps is not None or allow_patch or allow_render or retry):
        raise ValueError("Execution flags need --execute PLAN_ID")
    plan = preflight(w, spec)
    key = plan["plan_id"]
    if expected_plan is not None and expected_plan != key:
        raise ValueError("Plan changed; inspect inputs and the new plan ID")
    root = w.workspace / "flows"
    directory = root / key
    path = directory / "state.json"
    if directory.resolve() != directory:
        raise ValueError("Linked flow location")
    if expected_plan is not None or desk:
        folder(folder(w.workspace, "flows"), key)
        with exclusive(directory):
            state = restore(w, path, plan)
            if expected_plan is not None:
                advance(w, spec, plan, directory, state, steps or 12, retry, allow_patch, allow_render)
            result = snapshot(w, spec, plan, state, path)
            if desk:
                from .flow_desk import export

                result["desk"] = export(w, spec, result, directory)
            return result
    return snapshot(w, spec, plan, restore(w, path, plan), path)
