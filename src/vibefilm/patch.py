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
from .sound import load
from .spec import Span


def patch_dir(w):
    name = w.config.frame_patches
    if not name or ":" in name or "\\" in name or ".." in Path(name).parts or Path(name).anchor:
        raise ValueError("Set frame_patches to a project-relative directory")
    path = w.root / name
    if path.resolve() != path or not path.is_dir() or path == w.root or path.is_relative_to(w.workspace):
        raise ValueError("Use a real patch directory inside the project, outside .vibefilm")
    return path


def read_frame(w, n, *, directory=None):
    base = patch_dir(w) if directory is None else directory
    path = base / f"{n:08d}.png"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32_000_000:
        raise ValueError(f"Expected a local RGB PNG up to 32 MB for frame {n}")
    raw = path.read_bytes()
    info = w.video.info
    with Image.open(BytesIO(raw), formats=["PNG"]) as image:
        if image.size != (info["width"], info["height"]) or image.mode != "RGB" or image.is_animated:
            raise ValueError(f"Frame {n}: use a single RGB PNG matching the video size")
        return image.copy(), hashlib.sha256(raw).hexdigest()


def inputs(w, ticket, audio_track=None, render_set=None, *, allow_stale_render_set=False):
    contract = w.repair_plan(ticket)
    t = w.video
    m = t.info
    if m["audio"] and audio_track is None:
        raise ValueError("Patch expects a silent input or an explicit audio_track")
    if m["rotation"] or Fraction(m["ratio"]) != Fraction(m["width"], m["height"]):
        raise ValueError("Patch requires an unrotated, square-pixel video intermediate")
    if t.pts[0] != 0 or t.n < 2 or t.n > 10000 or m["width"] * m["height"] * t.n > 1_000_000_000:
        raise ValueError("Patch supports 2..10000 frames starting at PTS zero, up to 1 Gpx total")
    dt = t.at(1)
    if dt <= 0 or t.duration != dt * t.n or any(t.at(i) != i * dt for i in range(t.n)):
        raise ValueError("Patch requires constant frame timing (e.g. 24, 25, 30, 29.97 or 50 fps)")
    if (
        contract["allowed_frames"] > w.config.limits.max_frames
        or contract["allowed_frames"] * m["width"] * m["height"] > w.config.limits.max_pixels
    ):
        raise ValueError("Patch exceeds project frame or pixel budget")
    set_dir = dep_hashes = None
    if render_set is not None:
        from .render import load_artifact_set

        frames, set_dir, dep_hashes = load_artifact_set(
            w, render_set, contract, allow_stale=allow_stale_render_set
        )
    else:
        frames = {n: read_frame(w, n)[1] for s in ticket.targets for n in range(s.start, s.end)}
    clip = None
    if audio_track is not None:
        clip = load(w, audio_track, Span(start=0, end=t.n))
        if not clip.complete:
            raise ValueError("Patch audio requires full coverage of the picture, without gaps")
    return contract, frames, clip, set_dir, dep_hashes


def container_for(dt):
    """Matroska stores 1 ms ticks; other constant rates go to MP4 with an exact per-track timescale."""
    return ("matroska", ".mkv") if (dt * 1000).denominator == 1 else ("mp4", ".mp4")


def audio_info(clip):
    return dict(
        track=clip.meta["id"],
        rate=clip.meta["rate"],
        channels=clip.meta["channels"],
        samples=len(clip.pcm),
        pcm_sha256=hashlib.sha256(clip.pcm).hexdigest(),
    )


def signature(frames, clip, render_set=None, dep_hashes=None, allow_stale_render_set=False):
    if render_set is not None:
        return digest(
            [
                frames,
                clip.key if clip else None,
                render_set,
                dep_hashes or [],
                bool(allow_stale_render_set),
            ]
        )
    return digest([frames, clip.key if clip else None])


def check_audio(path, expected):
    """Check the actual muxed stream, including its tail (no window trimming or padding)."""
    with video(path) as (container, _):
        if len(container.streams.audio) != int(expected is not None):
            raise ValueError("Unexpected revision audio stream count")
        if expected is None:
            return None
        stream = container.streams.audio[0]
        rate = expected["rate"]
        if stream.codec_context.name != "pcm_s16le":
            raise ValueError("Expected PCM16 revision audio")
        actual = hashlib.sha256()
        count = 0
        for frame in container.decode(stream):
            if (
                frame.sample_rate != rate
                or len(frame.layout.channels) != expected["channels"]
                or frame.format.name != "s16"
                or frame.pts is None
                or abs(frame.pts * frame.time_base - Fraction(count, rate)) > Fraction(1, 2000)
            ):
                raise ValueError("Revision audio format or timestamps changed")
            actual.update(frame.to_ndarray().astype("<i2", copy=False).tobytes())
            count += frame.samples
        return expected | dict(
            checked_samples=count,
            decoded_sha256=actual.hexdigest(),
            passed=count == expected["samples"] and actual.hexdigest() == expected["pcm_sha256"],
        )


def encode(w, hashes, dest, clip=None, *, source_dir=None):
    t = w.video
    dt = t.at(1)
    with (
        video(w.source) as (src, stream),
        dest.open("xb") as out,
        av.open(out, "w", format=container_for(dt)[0]) as mux,
    ):
        target = mux.add_stream("ffv1", rate=1 / dt)
        target.time_base = dt
        target.width = t.info["width"]
        target.height = t.info["height"]
        target.pix_fmt = "bgr0"
        if clip is not None:
            rate = clip.meta["rate"]
            audio = mux.add_stream("pcm_s16le", rate=rate)
            layout = "stereo" if clip.meta["channels"] == 2 else "mono"
            audio.layout = layout
        count = 0
        for n, frame in enumerate(src.decode(stream)):
            if n >= t.n or frame.pts != t.pts[n] or frame.time_base != t.unit:
                raise ValueError("Patch source timing changed")
            if n in hashes:
                image, sha = read_frame(w, n, directory=source_dir)
                if sha != hashes[n]:
                    raise ValueError("Patch frame changed during export")
            else:
                image = frame.to_image()
            out_frame = av.VideoFrame.from_image(image)
            out_frame.time_base = dt
            out_frame.pts = n
            mux.mux(target.encode(out_frame))
            if clip is not None:
                start, end = clip.edges[n : n + 2]
                pcm = clip.pcm[start:end].astype("=i2", copy=False).reshape(1, -1)
                block = av.AudioFrame.from_ndarray(pcm, format="s16", layout=layout)
                block.pts = start
                block.time_base = Fraction(1, rate)
                block.sample_rate = rate
                mux.mux(audio.encode(block))
            count += 1
        mux.mux(target.encode())
        if clip is not None:
            mux.mux(audio.encode())
        if count != t.n:
            raise ValueError("Incomplete source decode")
    t.unchanged()


def render(
    w, ticket, expected, directory, audio_track=None, render_set=None, *, allow_stale_render_set=False
):
    # inputs() already verified the render_set once; reuse it instead of re-hashing every PNG.
    contract, frames, clip, set_dir, dep_hashes = inputs(
        w, ticket, audio_track, render_set, allow_stale_render_set=allow_stale_render_set
    )
    if render_set is not None:
        from .render import load_artifact_set
    if signature(frames, clip, render_set, dep_hashes, allow_stale_render_set) != expected:
        raise ValueError("Patch input changed; plan again")
    suffix = container_for(w.video.at(1))[1]
    with TemporaryDirectory(dir=directory, prefix=".draft-") as temp:
        draft = Path(temp) / ("draft" + suffix)
        expected_audio = audio_info(clip) if clip is not None else None
        if set_dir is None:
            encode(w, frames, draft, clip)
        else:
            encode(w, frames, draft, clip, source_dir=set_dir)
        check = copy(w)
        check.ref = draft
        check.reference = None
        result = check.verify(ticket)
        result["adapter"] = "png-ffv1"
        result["replaced_frames"] = len(frames)
        if render_set is not None:
            result["render_set"] = render_set
            if allow_stale_render_set:
                result["allow_stale_render_set"] = True
        audio = check_audio(draft, expected_audio)
        if audio is not None:
            result["audio"] = audio
            result["comparison"] = "full-resolution RGB24 + presentation times; selected PCM16 + timing"
            result["passed"] = result["passed"] and audio["passed"]
        if result["passed"]:
            # Publish only a verified revision. Crash recovery never overwrites an old file.
            name = "revision-" + result["reference"][:24] + suffix
            final = directory / name
            if final.exists() or final.is_symlink():
                raise ValueError("Revision destination already exists")
            if set_dir is not None:
                # Re-verify render_set & declared dependency freshness before publishing revision.
                after_frames, _, after_deps = load_artifact_set(
                    w, render_set, contract, allow_stale=allow_stale_render_set
                )
                if (
                    signature(after_frames, clip, render_set, after_deps, allow_stale_render_set)
                    != expected
                ):
                    raise ValueError(
                        "Patch render_set or dependencies changed during export; plan again"
                    )
            w.video.unchanged()
            draft.rename(final)
            result["artifacts"] = {"revision.mkv": final.relative_to(w.root).as_posix()}
        return result
