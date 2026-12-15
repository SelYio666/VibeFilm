"""Ridgeline: generate a damaged clip, redraw only the approved frames, then verify."""

from __future__ import annotations

import argparse
import json
from fractions import Fraction
from pathlib import Path

import av
from PIL import Image, ImageDraw

from vibefilm.media import video, write_json
from vibefilm.workflow import Workflow


def draw(n):
    # Painted paper mountains and a lift crossing the pass at dusk.
    night = n >= 60
    sky, sun, far, near, rock, ink = (
        ("#163657", "#ffe8b4", "#345777", "#24465c", "#102a42", "#081d31")
        if night
        else ("#ffd394", "#ffedb7", "#e39060", "#bb5743", "#69364a", "#2b273e")
    )
    im = Image.new("RGB", (640, 360), sky)
    d = ImageDraw.Draw(im)
    if night:
        for i in range(48):
            x, y = (83 * i + 211) % 640, (i * i * 23) % 155
            d.rectangle((x, y, x + 1, y + 1), sun)
    d.ellipse((413, 35, 523, 145), sun)
    if night:
        d.ellipse((399, 29, 499, 129), sky)
    d.polygon(
        [
            (0, 209),
            (95, 100),
            (117, 117),
            (159, 78),
            (292, 215),
            (419, 140),
            (454, 168),
            (550, 81),
            (640, 157),
            (640, 360),
            (0, 360),
        ],
        far,
    )
    d.polygon(
        [(0, 175), (120, 244), (227, 156), (353, 258), (539, 174), (640, 210), (640, 360), (0, 360)],
        near,
    )
    d.polygon([(0, 222), (176, 297), (302, 250), (364, 278), (640, 158), (640, 360), (0, 360)], rock)
    d.polygon([(0, 278), (172, 352), (392, 313), (640, 247), (640, 360), (0, 360)], ink)
    for x in [12, 48, 62, 113, 505, 528, 559, 598, 619]:
        y = 290 + x // 3 if x < 200 else 270 - (x - 500) // 4
        d.polygon([(x - 19, y + 10), (x, y - 35 - x % 33), (x + 19, y + 10)], ink)
    d.line((0, 137, 640, 41), ink, 3)
    x = 63 + round(4.3 * n)
    y = 137 - round(0.15 * x)
    d.line((x, y, x, y + 36), ink, 5)
    d.line((x - 13, y + 2, x + 13, y - 2), ink, 7)
    d.rounded_rectangle(
        (x - 42, y + 29, x + 42, y + 100), radius=14, fill="#fc623f", outline=ink, width=4
    )
    for dx in (-32, -9, 14):
        d.rounded_rectangle((x + dx, y + 40, x + dx + 18, y + 70), radius=4, fill=sun if night else ink)
    d.line((x - 39, y + 80, x + 39, y + 80), sun, 4)
    return im


def damaged(n):
    if n in (19, 73):
        return Image.new("RGB", (640, 360), "black" if n == 19 else "white")
    if 33 <= n < 45:
        n = 32
    if 101 <= n < 112:  # Intentional pause; protects an editorial choice.
        n = 100
    return draw(n)


def encode(path, images, pcm=None):
    with path.open("xb") as out, av.open(out, mode="w", format="matroska") as mux:
        stream = mux.add_stream("ffv1", rate=25)
        stream.width = 640
        stream.height = 360
        stream.pix_fmt = "bgr0"
        if pcm is not None:
            sound = mux.add_stream("pcm_s16le", rate=48000)
            sound.layout = "stereo"
        for n, image in enumerate(images):
            frame = av.VideoFrame.from_image(image)
            frame.time_base = Fraction(1, 25)
            frame.pts = n
            mux.mux(stream.encode(frame))
            if pcm is not None and n % 5 == 0:
                offset = n * 1920
                block = av.AudioFrame.from_ndarray(
                    pcm[offset : offset + 9600].reshape(1, -1), format="s16", layout="stereo"
                )
                block.sample_rate, block.pts, block.time_base = 48000, offset, Fraction(1, 48000)
                mux.mux(sound.encode(block))
        if pcm is not None:
            mux.mux(sound.encode())
        mux.mux(stream.encode())


def redraw(w, contract):
    approved = {}
    for segment in contract["segments"]:
        first = segment["first"]
        if not first or first["source"] != "ridgeline" or first["step_q"] != "1":
            raise ValueError("Example supports only the original Ridgeline mapping")
        for i in range(segment["start"], segment["end"]):
            approved[i] = first["source_frame"] + (i - segment["start"])
    with video(w.source) as (obj, stream):
        for n, frame in enumerate(obj.decode(stream)):
            yield draw(approved[n]) if n in approved else frame.to_image()


def demo(root):
    root = Path(root)
    root.mkdir(exist_ok=True, parents=True)
    if any(root.iterdir()):
        raise ValueError("Choose an empty directory for the demo")
    project = root / "vibefilm.json"
    config = dict(
        version=1,
        title="山间缆车  /  Ridgeline",
        video="A.mkv",
        shots=[
            dict(id="day", start=0, end=60, source="ridgeline"),
            dict(id="night", start=60, end=120, source="ridgeline", source_start=60),
        ],
        audit=dict(ignore=[dict(start=100, end=112)]),
        cues=[dict(id="summit", frame=60, title="Nightfall")],
    )
    encode(root / "A.mkv", (damaged(n) for n in range(120)))
    write_json(project, config)
    w = Workflow(project)
    page = w.audit()
    # The fixture has a known answer key. Never approve real detector hits automatically.
    targets = [dict(start=19, end=20), dict(start=33, end=45), dict(start=73, end=74)]
    ticket = dict(version=1, source=page["source"], audit_id=page["audit_id"], targets=targets)
    contract = w.repair_plan(ticket)
    write_json(root / "repair.json", ticket)
    write_json(root / "plan.json", contract)
    encode(root / "B.mkv", redraw(w, contract))
    write_json(project, config | dict(reference="B.mkv"))
    w = Workflow(project)
    check = w.verify(ticket)
    write_json(root / "verification.json", check)
    if not check["passed"]:
        raise ValueError("Demo verification failed")
    return project


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    w = Workflow(demo(parser.parse_args().folder))
    report = w.audit(report=True, compare=True)
    print(
        json.dumps(
            dict(
                counts=report["counts"],
                report=str(w.root / report["artifacts"]["audit.html"]),
                verification=str(w.root / "verification.json"),
            )
        )
    )
