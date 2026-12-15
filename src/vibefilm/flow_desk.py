"""Self-contained flow snapshot and offline editor; no shell bridge or embedded credentials."""

from __future__ import annotations

import base64
import json
import math
from importlib.resources import files
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile

from .audit import binding
from .media import digest


def evidence(w, spec, snapshot):
    nums = []
    for s, info in zip(spec.steps, snapshot["steps"], strict=True):
        if s.op in ("review", "packet"):
            frames = [info["focus"]]
        elif s.op in ("verify", "patch", "sound_verify"):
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
    # Prioritize the revision and its corresponding A frames. A desk is not a full-film export.
    requests = {}
    remaining = cap
    for idx in reversed(range(len(nums))):
        info = snapshot["steps"][idx]
        revision = info.get("artifacts", {}).get("revision.mkv")
        other = revision or ("ref" if info.get("reference") else None)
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
        ref = info.get("artifacts", {}).get("revision.mkv") or ("ref" if info.get("reference") else None)
        cards.append(
            [
                dict(
                    frame=n, time=w.locate(n)["time"], a=requests["source", n], b=requests.get((ref, n))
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
        canPatch=bool(w.config.frame_patches),
        hasRef=bool(w.ref),
        hasAudio=bool(w.video.info["audio"]),
        profiles=list(w.config.profiles),
        tracks=[t.id for t in w.config.tracks],
        title=w.config.title,
    )
    payload = json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(",", ":")).replace(
        "<", r"\u003c"
    )
    dest = directory / ("desk-" + digest([template, snapshot])[:16] + ".html")
    f = NamedTemporaryFile(dir=directory, delete=False)
    try:
        with f:
            f.write(template.replace("@@DATA@@", payload).encode("utf8"))
        Path(f.name).replace(dest)
    finally:
        Path(f.name).unlink(missing_ok=True)
    return dest.relative_to(w.root).as_posix()
