"""Generate two original geometric test clips, a one-frame mismatch, and a hard cut."""

from __future__ import annotations

import argparse
import json
import math
import struct
import wave
from fractions import Fraction
from pathlib import Path

import av
from PIL import Image, ImageDraw


def draw(n, late=False):
    night = n >= 48
    bg, grid, ink, accent = (
        ("#17273e", "#293d56", "#d3e2f7", "#f9b66f")
        if night
        else ("#efe9d6", "#ded9c5", "#22505a", "#db5836")
    )
    canvas = Image.new("RGB", (640, 360), bg)
    d = ImageDraw.Draw(canvas)
    for x in range(0, 640, 32):
        d.line((x, 0, x, 360), grid)
    for y in range(0, 360, 32):
        d.line((0, y, 640, y), grid)
    d.rectangle((34, 38, 44, 48), accent)
    d.text((54, 36), "MOTION STUDY    /    01", fill=ink)
    d.line((35, 309, 604, 309), ink, 2)
    for x in range(40, 610, 20):
        d.line((x, 309, x, 315), ink)
    d.line((320, 82, 320, 286), ink, 1)
    i = n - (1 if late else 0)
    x = round(320 + (i - 24) * 7.6) if n < 48 else 502 - (i - 48) * 6
    y = round(180 + 48 * math.sin(i * math.pi / 24))
    d.ellipse((x - 34, y - 34, x + 34, y + 34), accent)
    d.ellipse((x - 7, y - 7, x + 7, y + 7), ink)
    d.ellipse((272, 132, 368, 228), outline=ink, width=2)
    return canvas


def generate(path, late=False, ticks=None, start=0):
    if path.exists():
        raise FileExistsError(path)
    times = list(range(96)) if ticks is None else ticks
    with av.open(str(path), mode="w") as container:
        stream = container.add_stream("mpeg4", rate=24)
        stream.width = 640
        stream.height = 360
        stream.pix_fmt = "yuv420p"
        stream.gop_size = 12
        stream.codec_context.time_base = Fraction(1, 24)
        for n, t in enumerate(times):
            frame = av.VideoFrame.from_image(draw(n, late))
            frame.time_base = Fraction(1, 24)
            frame.pts = start + t
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)


def tone(path, mixed):
    """A short tone and a delayed companion, with a quiet bed only in the mix."""
    rate = 48000
    samples = bytearray()
    for n in range(rate * 4):
        t = n / rate
        age = t - 1
        pulse = 0
        if 0 <= age < 0.22:
            pulse = 0.34 * math.cos(2 * math.pi * 740 * age) * math.exp(-17 * age)
        if mixed:
            pulse += 0.055 * math.sin(2 * math.pi * 165 * t)
        samples.extend(struct.pack("<h", round(pulse * 32767)))
    with wave.open(str(path), "wb") as f:
        f.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        f.writeframes(samples)


def demo(folder):
    folder.mkdir(exist_ok=True, parents=True)
    project = folder / "vibefilm.json"
    a = folder / "a.mp4"
    b = folder / "b.mp4"
    stems = [folder / "mix.wav", folder / "hit.wav"]
    if any(p.exists() for p in (a, b, project, *stems)):
        raise FileExistsError("Use a fresh demo directory")
    generate(a)
    generate(b, late=True)
    tone(stems[0], True)
    tone(stems[1], False)
    params = {
        "version": 1,
        "allow_preview": True,
        "title": "Orbit • 接触帧对照",
        "video": "a.mp4",
        "reference": "b.mp4",
        "tracks": [
            {"id": "mix", "label": "混音 · Mix", "wav": "mix.wav"},
            {"id": "hit", "label": "触点 · Hit", "wav": "hit.wav"},
            {"id": "late", "label": "延迟 · +125 ms", "wav": "hit.wav", "delay_ms": 125},
        ],
        "cues": [
            {"id": "contact", "frame": 24, "title": "Cross the ring"},
            {"id": "night", "time": "00:02.000", "title": "Day → night"},
        ],
        "defaults": {"radius": 4, "width": 640, "language": "zh"},
        "scan": {"threshold": 0.25, "min_gap": 6},
        "profiles": {
            "studio": {"compare": "frame", "format": "png", "listen": True, "radius": 18},
            "pair": {"compare": "frame", "format": "png"},
            "sparse": {"step": 8, "radius": 24, "width": 360},
            "english": {"language": "en", "compare": "time"},
        },
        "limits": {"max_frames": 48, "max_pixels": 64000000},
    }
    project.write_text(json.dumps(params, ensure_ascii=False, indent=2) + "\n", "utf-8")
    return project


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    print(demo(parser.parse_args().folder))
