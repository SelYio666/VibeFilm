"""A local image-sequence adapter. No commands, code loading or source replacement."""

from __future__ import annotations

import hashlib
from copy import copy
from fractions import Fraction
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import av
from PIL import Image

from .media import digest, video


def patch_dir(w):
    name = w.config.frame_patches
    if not name or ":" in name or "\\" in name or ".." in Path(name).parts or Path(name).anchor:
        raise ValueError("Set frame_patches to a project-relative directory")
    path = w.root / name
    if path.resolve() != path or not path.is_dir() or path == w.root or path.is_relative_to(w.workspace):
        raise ValueError("Use a real patch directory inside the project, outside .vibefilm")
    return path


def read_frame(w, n):
    path = patch_dir(w) / f"{n:08d}.png"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32_000_000:
        raise ValueError(f"Expected a local RGB PNG up to 32 MB for frame {n}")
    raw = path.read_bytes()
    info = w.video.info
    with Image.open(BytesIO(raw), formats=["PNG"]) as image:
        if image.size != (info["width"], info["height"]) or image.mode != "RGB" or image.is_animated:
            raise ValueError(f"Frame {n}: use a single RGB PNG matching the video size")
        return image.copy(), hashlib.sha256(raw).hexdigest()


def inputs(w, ticket):
    contract = w.repair_plan(ticket)
    t = w.video
    m = t.info
    if m["audio"] or m["rotation"] or Fraction(m["ratio"]) != Fraction(m["width"], m["height"]):
        raise ValueError("Patch requires a silent, unrotated, square-pixel video intermediate")
    if t.pts[0] != 0 or t.n < 2 or t.n > 10000 or m["width"] * m["height"] * t.n > 1_000_000_000:
        raise ValueError("Patch supports 2..10000 frames starting at PTS zero, up to 1 Gpx total")
    dt = t.at(1)
    if (
        (dt * 1000).denominator != 1
        or t.duration != dt * t.n
        or any(t.at(i) != i * dt for i in range(t.n))
    ):
        raise ValueError("Patch requires constant, millisecond-exact timing (e.g. 25 or 50 fps)")
    if (
        contract["allowed_frames"] > w.config.limits.max_frames
        or contract["allowed_frames"] * m["width"] * m["height"] > w.config.limits.max_pixels
    ):
        raise ValueError("Patch exceeds project frame or pixel budget")
    frames = {n: read_frame(w, n)[1] for s in ticket.targets for n in range(s.start, s.end)}
    return contract, frames


def encode(w, hashes, dest):
    t = w.video
    dt = t.at(1)
    with (
        video(w.source) as (src, stream),
        dest.open("xb") as out,
        av.open(out, "w", format="matroska") as mux,
    ):
        target = mux.add_stream("ffv1", rate=1 / dt)
        target.width = t.info["width"]
        target.height = t.info["height"]
        target.pix_fmt = "bgr0"
        count = 0
        for n, frame in enumerate(src.decode(stream)):
            if n >= t.n or frame.pts != t.pts[n] or frame.time_base != t.unit:
                raise ValueError("Patch source timing changed")
            if n in hashes:
                image, sha = read_frame(w, n)
                if sha != hashes[n]:
                    raise ValueError("Patch frame changed during export")
            else:
                image = frame.to_image()
            out_frame = av.VideoFrame.from_image(image)
            out_frame.time_base = dt
            out_frame.pts = n
            mux.mux(target.encode(out_frame))
            count += 1
        mux.mux(target.encode())
        if count != t.n:
            raise ValueError("Incomplete source decode")
    t.unchanged()


def render(w, ticket, expected, directory):
    _, frames = inputs(w, ticket)
    if digest(frames) != expected:
        raise ValueError("Patch input changed; plan again")
    with TemporaryDirectory(dir=directory, prefix=".draft-") as temp:
        draft = Path(temp) / "draft.mkv"
        encode(w, frames, draft)
        check = copy(w)
        check.ref = draft
        check.reference = None
        result = check.verify(ticket)
        result["adapter"] = "png-ffv1"
        result["replaced_frames"] = len(frames)
        if result["passed"]:
            # Publish only a verified revision. Crash recovery never overwrites an old file.
            name = "revision-" + result["reference"][:24] + ".mkv"
            final = directory / name
            if final.exists() or final.is_symlink():
                raise ValueError("Revision destination already exists")
            draft.rename(final)
            result["artifacts"] = {"revision.mkv": final.relative_to(w.root).as_posix()}
        return result
