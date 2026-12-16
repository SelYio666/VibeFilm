"""Self-contained flow snapshot and offline editor; no shell bridge or embedded credentials."""

from __future__ import annotations

import base64
import json
import math
from fractions import Fraction
from importlib.resources import files
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image

from . import __version__
from . import render as render_mod
from .audit import binding
from .media import digest, read_json


def _render_set_preview(w, manifest_rel: str, frame: int, size: tuple[int, int]) -> str | None:
    try:
        mpath = w.root / manifest_rel
        if not mpath.is_relative_to(w.workspace) or mpath.is_symlink() or not mpath.is_file():
            return None
        manifest = read_json(mpath)
        entry = manifest.get("frames", {}).get(str(frame))
        if not entry:
            return None
        fpath = mpath.parent / entry["file"]
        if fpath.is_symlink() or not fpath.is_file():
            return None
        with Image.open(fpath, formats=["PNG"]) as im:
            rgb = im.convert("RGB")
            if rgb.size != size:
                rgb = rgb.resize(size, Image.Resampling.LANCZOS)
            buf = BytesIO()
            rgb.save(buf, format="JPEG", quality=91)
            return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None


def _linked_render_receipt(w, snapshot: dict) -> dict | None:
    """If a patch step uses a render_set, load its verified render receipt for workbench context."""
    for step in reversed(snapshot["steps"]):
        if step["op"] == "render":
            facts = step.get("facts") or {}
            if facts.get("summary"):
                return dict(
                    origin="flow_render_step",
                    plan_id=step.get("render_plan_id"),
                    artifact_set_id=facts.get("artifact_set_id"),
                    status=step.get("status"),
                    mode=facts.get("mode", "local"),
                    summary=facts.get("summary"),
                    shots=facts.get("shots", step.get("shots", [])),
                    protected_frames=step.get("protected_frames"),
                    protected_neighbors=step.get("protected_neighbors", []),
                    blockers=step.get("blockers", []),
                    corrupt_frames=step.get("corrupt_frames", []),
                    next_action=facts.get("next_action") or step.get("next_action"),
                )
            return dict(
                origin="flow_render_plan",
                plan_id=step.get("render_plan_id"),
                artifact_set_id=None,
                status=step.get("status"),
                mode="local" if step.get("can_execute") else "external_or_blocked",
                summary=dict(
                    total_frames=step.get("allowed_frames", 0),
                    cache_hits=step.get("cache_hits", 0),
                    rendered_frames=0,
                    to_render=step.get("to_render", 0),
                    corrupt_cache_frames=step.get("corrupt_cache_frames", 0),
                    bypass_cache_frames=step.get("bypass_cache_frames", 0),
                    rendered_frame_numbers=[],
                    cached_frame_numbers=[],
                ),
                shots=step.get("shots", []),
                protected_frames=step.get("protected_frames"),
                protected_neighbors=step.get("protected_neighbors", []),
                blockers=step.get("blockers", []),
                corrupt_frames=step.get("corrupt_frames", []),
                next_action=step.get("next_action"),
            )
        rset = step.get("render_set") or (step.get("facts") or {}).get("render_set")
        if step["op"] == "patch" and rset:
            try:
                rec = render_mod.published_set_receipt(w, rset)
                rplan_id = rec["plan_id"]
                return dict(
                    origin="linked_render_set",
                    plan_id=rplan_id,
                    execution_id=rec.get("execution_id"),
                    artifact_set_id=rset,
                    status=rec.get("status"),
                    mode=rec.get("mode", "local"),
                    summary=rec.get("summary"),
                    shots=rec.get("shots", []),
                    protected_frames=rec.get("protected_frames"),
                    protected_neighbors=rec.get("protected_neighbors", []),
                    blockers=[],
                    corrupt_frames=[],
                    next_action=rec.get("next_action"),
                )
            except Exception:
                continue
    return None


def _project_shots(w) -> list[dict]:
    reg = w._renderers
    cfg = w.config.render
    rows = []
    for s in w.shots:
        sr = None
        if cfg is not None:
            sr = cfg.shots.get(s.id)
            if sr is None and cfg.default_adapter:
                sr = None
        adapter_id = sr.adapter if sr else (cfg.default_adapter if cfg else None)
        adapter = reg.get(adapter_id) if adapter_id else None
        rows.append(
            dict(
                id=s.id,
                start=s.start,
                end=s.end,
                frames=s.end - s.start,
                source=s.source,
                source_start=s.source_start,
                step_q=str(Fraction(s.step_num, s.step_den)),
                adapter=adapter_id,
                adapter_version=adapter.version if adapter else None,
                adapter_kind=adapter.capabilities.kind if adapter else None,
                adapter_status=adapter.capabilities.status
                if adapter
                else ("unregistered" if adapter_id else "unconfigured"),
                scene=sr.scene if sr else None,
                dependencies=len(sr.dependencies) + (len(cfg.dependencies) if cfg else 0)
                if sr
                else (len(cfg.dependencies) if cfg else 0),
                dependencies_complete=sr.dependencies_complete if sr else None,
            )
        )
    return rows


def _available_render_sets(w) -> list[str]:
    sets_root = w.workspace / "renders" / "sets"
    if not sets_root.exists() or sets_root.is_symlink() or not sets_root.is_dir():
        return []
    out = []
    for child in sorted(sets_root.iterdir()):
        if child.is_dir() and not child.is_symlink() and (child / "manifest.json").is_file():
            try:
                rec = render_mod.published_set_receipt(w, child.name)
            except (ValueError, OSError):
                continue
            if rec.get("source") != w.video.sha or rec.get("engine") != __version__:
                continue
            out.append(child.name)
    return out[:32]


def _next_safe_action(snapshot: dict) -> str:
    st = snapshot["status"]
    pid = snapshot["plan_id"]
    if st == "planned":
        return (
            f"核对计划 ID 与用量后，在工程目录执行：vibefilm flow <flow.json> --execute {pid} --steps 1"
        )
    if st == "paused":
        return f"继续执行后续步骤：vibefilm flow <flow.json> --execute {pid}"
    if st == "awaiting_render_approval":
        return (
            f"核对渲染镜头、目标帧与缓存统计后，仅在本机授权渲染："
            f"vibefilm flow <flow.json> --execute {pid} --allow-render --desk"
        )
    if st == "awaiting_approval":
        return (
            f"核对目标帧、保护区与音轨覆盖后，仅在本机独立授权合成："
            f"vibefilm flow <flow.json> --execute {pid} --allow-patch --desk"
        )
    if st in ("failed", "running"):
        return (
            f"先排查错误原因并确认无写入进程，再重试：vibefilm flow <flow.json> --execute {pid} --retry"
        )
    if st == "rejected":
        return "验收未通过，未发布修订片。请查阅越界/剩余候选或音频摘要并修正后再重新规划。"
    if st == "completed":
        last = snapshot["steps"][-1]
        if last["op"] == "render":
            rset = (last.get("facts") or {}).get("artifact_set_id")
            if rset:
                return (
                    f"阶段一渲染已完成（render_set={rset}）。阶段二请在 patch 流程中引用该 render_set "
                    "重新预检，并单独使用 --allow-patch 授权合成与音画验收。"
                )
        if snapshot.get("passed") is True:
            return "已完成全部步骤并通过音画验收；可保留原片与独立修订片用于下一轮迭代。"
        return "步骤已执行完毕（当前流程不含验收门禁）。"
    return "请回到本机 CLI 或 Python 宿主核对状态后继续。"


def evidence(w, spec, snapshot):
    nums = []
    for s, info in zip(spec.steps, snapshot["steps"], strict=True):
        if s.op in ("review", "packet"):
            frames = [info["focus"]]
        elif s.op in ("verify", "patch", "render", "sound_verify"):
            frames = [(r.start + r.end - 1) // 2 for r in s.ticket.targets[:6]]
        elif s.op == "audit":
            frames = [
                r["location"]["frame"] for r in w.audit(s.offset, min(s.limit, 4), s.kind)["items"]
            ] or [0]
        else:
            frames = [s.start]
        nums.append(frames)
    width = min(800, w.video.info["width"])
    size = w.video.dimensions(width)
    cap = min(32, w.config.limits.max_frames, w.config.limits.max_pixels // math.prod(size))
    # Prioritize the revision or rendered artifact set and corresponding A frames.
    requests = {}
    remaining = cap
    for idx in reversed(range(len(nums))):
        info = snapshot["steps"][idx]
        revision = info.get("artifacts", {}).get("revision.mkv")
        rset_manifest = info.get("artifacts", {}).get("render_set")
        other = (
            revision
            or (("rset:" + rset_manifest) if rset_manifest else None)
            or ("ref" if info.get("reference") else None)
        )
        for n in nums[idx]:
            keys = [("source", n)] + ([(other, n)] if other else [])
            missing = [k for k in keys if k not in requests]
            if len(missing) > remaining:
                continue
            for k in missing:
                requests[k] = str(len(requests))
            remaining -= len(missing)
    images = {}
    for label in dict.fromkeys(k[0] for k in requests):
        if label.startswith("rset:"):
            manifest_rel = label[5:]
            for source, n in list(requests):
                if source == label:
                    encoded = _render_set_preview(w, manifest_rel, n, size)
                    if encoded is not None:
                        images[requests[label, n]] = encoded
            continue
        t = (
            w.video
            if label == "source"
            else w.reference
            if label == "ref"
            else w._timeline(w.root / label)
        )
        shots = [n for source, n in requests if source == label]
        for n, image in t.images(shots, width).items():
            buf = BytesIO()
            image.save(buf, format="JPEG", quality=91)
            images[requests[label, n]] = base64.b64encode(buf.getvalue()).decode("ascii")
    cards = []
    for frames, info in zip(nums, snapshot["steps"], strict=True):
        rset_manifest = info.get("artifacts", {}).get("render_set")
        ref = (
            info.get("artifacts", {}).get("revision.mkv")
            or (("rset:" + rset_manifest) if rset_manifest else None)
            or ("ref" if info.get("reference") else None)
        )
        cards.append(
            [
                dict(
                    frame=n,
                    time=w.locate(n)["time"],
                    a=requests["source", n],
                    b=requests.get((ref, n)) if requests.get((ref, n)) in images else None,
                )
                for n in frames
                if ("source", n) in requests
            ]
        )
    return images, cards


def export(w, spec, snapshot, directory):
    template = files("vibefilm").joinpath("flow.html").read_text("utf8")
    images, cards = evidence(w, spec, snapshot)
    data = dict(
        snapshot=snapshot,
        recipe=spec.model_dump(exclude_none=True),
        images=images,
        cards=cards,
        frames=w.video.n,
        auditId=binding(w),
        canPatch=bool(w.config.frame_patches) or bool(_available_render_sets(w)),
        canRender=bool(w.config.render),
        hasRef=bool(w.ref),
        hasAudio=bool(w.video.info["audio"]),
        profiles=list(w.config.profiles),
        tracks=[t.id for t in w.config.tracks],
        projectShots=_project_shots(w),
        renderAdapters=w.renderers(),
        renderSets=_available_render_sets(w),
        linkedRender=_linked_render_receipt(w, snapshot),
        nextSafeAction=_next_safe_action(snapshot),
        title=w.config.title,
    )
    payload = json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(",", ":")).replace(
        "<", r"\u003c"
    )
    dest = directory / ("desk-" + digest([template, snapshot, data["linkedRender"]])[:16] + ".html")
    f = NamedTemporaryFile(dir=directory, delete=False)
    try:
        with f:
            f.write(template.replace("@@DATA@@", payload).encode("utf8"))
        Path(f.name).replace(dest)
    finally:
        Path(f.name).unlink(missing_ok=True)
    return dest.relative_to(w.root).as_posix()
