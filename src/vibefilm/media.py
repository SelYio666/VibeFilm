"""Frame identity from presentation timestamps, never inferred from average FPS."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from bisect import bisect_right
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from struct import Struct
from tempfile import NamedTemporaryFile

import av
from PIL import ImageChops, ImageStat

from .spec import clock


def digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    ).hexdigest()


def fingerprint(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path, obj):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(obj, f, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        except Exception:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path, limit=4000000):
    if path.stat().st_size > limit:
        raise ValueError("JSON size exceeds limit")
    return json.loads(path.read_text("utf-8-sig"))


def local(root, relative, *, srt=False, wav=False, otio=False):
    part = Path(relative)
    if (
        part.is_absolute()
        or part.drive
        or part.root
        or ".." in part.parts
        or ":" in relative
        or "\\" in relative
    ):
        raise ValueError("Use project-relative paths with / only")
    path = (root / part).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Outside project directory")
    if otio:
        if path.suffix.lower() != ".otio" or not path.is_file():
            raise ValueError("Expected a project-relative .otio JSON file")
        return path
    if wav:
        if path.suffix.lower() != ".wav" or not path.is_file():
            raise ValueError("Expected an existing project-relative WAV file")
        return path
    if srt:
        if path.suffix.lower() != ".srt" or not path.is_file():
            raise ValueError("Expected an existing project-relative SRT file")
        return path
    if path.suffix.lower() not in {".mp4", ".m4v", ".mov", ".mkv", ".webm"} or not path.is_file():
        raise ValueError("Expected an existing local MP4, MOV, MKV or WebM")
    return path


def folder(parent, name):
    path = parent / name
    path.mkdir(exist_ok=True)
    if path.resolve() != path:
        raise ValueError("Output directories cannot be links")
    return path


@contextmanager
def video(path):
    # A file object, not a URL or playlist. Do not follow nested media references.
    with (
        path.open("rb") as fd,
        av.open(
            fd,
            options={
                "protocol_whitelist": "",
                "format_whitelist": "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm",
            },
        ) as obj,
    ):
        s = next(
            (s for s in obj.streams.video if not (s.disposition & s.disposition.attached_pic)), None
        )
        if s is None:
            raise ValueError("No non-cover video stream")
        if not (0 < s.width * s.height <= 33554432):
            raise ValueError("Unsupported coded size")
        s.thread_type = "AUTO"
        s.thread_count = 6
        yield obj, s


def picture(frame, width, height):
    angle = frame.rotation % 360
    if angle in (90, 270):
        width, height = height, width
    im = frame.to_image(width=width, height=height)
    if angle:
        im = im.rotate(angle, expand=True)
    return im


# 6 bytes per frame, independent of audit thresholds and cut detection.
METRICS = Struct(">HHH")


def mad(a, b):
    return ImageStat.Stat(ImageChops.difference(a, b)).mean[0] / 255 if a is not None else 0.0


def scan(path, settings, limit):
    pts = []
    keys = []
    cuts = []
    previous = older = None
    metrics = bytearray()
    with video(path) as (obj, s):
        unit = Fraction(s.time_base)
        size = None
        for n, f in enumerate(obj.decode(s)):
            if n >= limit:
                raise ValueError("Decode exceeds max_index_frames")
            if f.pts is None or f.time_base != unit or (pts and f.pts <= pts[-1]):
                raise ValueError(f"Missing or non-increasing timestamp at frame {n}; normalize input")
            current = (f.width, f.height, f.rotation % 360)
            if current[2] not in (0, 90, 180, 270) or (size and current != size):
                raise ValueError("Unsupported geometry change or rotation")
            size = current
            pts.append(f.pts)
            tail = f.duration
            if f.key_frame:
                keys.append(n)
            small = f.to_image(width=64, height=36).convert("L")
            score = mad(previous, small)
            values = (ImageStat.Stat(small).mean[0] / 255, score, mad(older, small))
            metrics.extend(METRICS.pack(*(round(x * 65535) for x in values)))
            if settings.cuts and score >= settings.threshold:
                hit = {"frame": n, "score": round(score, 5)}
                if not cuts or n - cuts[-1]["frame"] >= settings.min_gap:
                    cuts.append(hit)
                elif score > cuts[-1]["score"]:
                    cuts[-1] = hit
            older, previous = previous, small
        if not pts:
            raise ValueError("No frames decoded")
        if s.frames and s.frames != len(pts):
            raise ValueError("Container frame count differs from decode; inspect media")
        origin = pts[0]
        estimated = False
        if not tail or tail <= 0:
            if s.duration and (s.start_time or 0) + s.duration > pts[-1]:
                tail = (s.start_time or 0) + s.duration - pts[-1]
            elif len(pts) > 1:
                tail = pts[-1] - pts[-2]
                estimated = True
            else:
                raise ValueError("No final frame duration")
        chapters = [
            {
                "title": c.get("metadata", {}).get("title", "")[:120],
                "at": str(c["start"] * c["time_base"] - origin * unit),
            }
            for c in obj.chapters()
        ]
        w, h, angle = size
        sar = s.codec_context.sample_aspect_ratio or Fraction(1)
        ratio = Fraction(w, h) * sar
        if angle in (90, 270):
            w, h = h, w
            ratio = 1 / ratio
        if not Fraction(1, 8) <= ratio <= 8:
            raise ValueError("Unsupported display aspect ratio")
        return dict(
            time_base=str(unit),
            pts=pts,
            metrics=base64.b64encode(metrics).decode("ascii"),
            tail=tail,
            tail_estimated=estimated,
            keys=keys,
            cuts=cuts,
            chapters=chapters,
            width=w,
            height=h,
            rotation=angle,
            ratio=str(ratio),
            codec=s.codec_context.name,
            audio=[
                {"rate": a.rate, "channels": a.channels, "codec": a.codec_context.name}
                for a in obj.streams.audio
            ],
        )


class Timeline:
    def __init__(self, video_path, cache, settings, limit):
        self.path = video_path

        def stamp():
            st = video_path.stat()
            return [st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns]

        self.stamp = stamp
        self.original = stamp()
        key = digest([3, av.__version__, video_path.name, str(video_path), settings.model_dump(), limit])
        f = cache / (key + ".json")
        info = {}
        if f.is_symlink():
            raise ValueError("Refusing linked index")
        if f.is_file():
            try:
                info = read_json(f, 256000000)
            except ValueError:
                pass
        verified = fingerprint(video_path) if settings.hash_on_read else None
        self.cached = (
            isinstance(info, dict)
            and info.get("stat") == self.original
            and bool(info.get("sha256"))
            and info.get("check") == digest({k: v for k, v in info.items() if k != "check"})
            and (verified is None or verified == info["sha256"])
        )
        if not self.cached:
            info = scan(video_path, settings, limit)
            info.update(stat=self.original, sha256=verified or fingerprint(video_path))
            self.unchanged()
            info["check"] = digest(info)
            write_json(f, info)
        self.info = info
        self.pts = info["pts"]
        self.unit = Fraction(info["time_base"])
        self.n = len(self.pts)
        self.duration = (self.pts[-1] + info["tail"] - self.pts[0]) * self.unit
        self.sha = info["sha256"]

    def unchanged(self):
        if self.stamp() != self.original:
            raise ValueError("Media changed during operation; retry with a stable source")

    def at(self, n):
        return (self.pts[n] - self.pts[0]) * self.unit

    def find(self, t):
        if not 0 <= t < self.duration:
            raise ValueError("Time outside the video")
        return bisect_right(self.pts, t / self.unit + self.pts[0]) - 1

    def row(self, n, rate):
        if not 0 <= n < self.n:
            raise ValueError(f"Frame outside 0..{self.n - 1}")
        t = self.at(n)
        end = self.at(n + 1) if n + 1 < self.n else self.duration
        return dict(
            frame=n,
            pts=self.pts[n],
            time_base=str(self.unit),
            time_q=str(t),
            time=clock(t),
            end_q=str(end),
            sample=round(t * rate),
            keyframe=n in self.info["keys"],
        )

    def dimensions(self, width):
        w = min(self.info["width"], width)
        return w, max(1, round(w / Fraction(self.info["ratio"])))

    def images(self, numbers, width):
        """Seek to a preceding sync point; verify timestamps, retry linearly if needed."""
        todo = sorted(set(numbers))
        size = self.dimensions(width)
        found = {}
        for seek in (True, False):
            with video(self.path) as (obj, s):
                if seek and todo[0] > 0:
                    try:
                        obj.seek(self.pts[todo[0]], stream=s, backward=True)
                    except (ValueError, av.error.FFmpegError):
                        continue
                i = 0
                for frame in obj.decode(s):
                    if frame.pts is None:
                        break
                    if frame.pts < self.pts[todo[i]]:
                        continue
                    if frame.pts != self.pts[todo[i]] or frame.time_base != self.unit:
                        break
                    found[todo[i]] = picture(frame, *size)
                    i += 1
                    if i == len(todo):
                        self.unchanged()
                        return found
            found.clear()
        raise ValueError("Decoded PTS did not match the index; no substitution made")
