"""Build a four-second listening test with two deliberate edits and a clean revision."""

import argparse
import wave
from pathlib import Path

import numpy as np
from make_demo import generate

from vibefilm.media import write_json
from vibefilm.workflow import Workflow


def edit_list():
    def obj(schema, **props):
        return dict(OTIO_SCHEMA=schema + ".1", **props)

    def time(value):
        return obj("RationalTime", rate=24.0, value=float(value))

    def clip(name, start):
        return obj(
            "Clip",
            name=name,
            source_range=obj("TimeRange", start_time=time(start), duration=time(48)),
            media_reference=obj("MissingReference"),
        )

    track = obj(
        "Track",
        name="Picture",
        kind="Video",
        children=[clip("白昼 · Day", 180), clip("入夜 · Night", 360)],
    )
    return obj("Timeline", name="Pulse", tracks=obj("Stack", name="tracks", children=[track]))


def music():
    t = np.arange(4 * 48000) / 48000
    x = np.zeros((len(t), 2))
    for start, note, level, pan in [
        (0, 50, 0.18, 0.3),
        (0.28, 57, 0.11, 0.8),
        (0.57, 62, 0.16, 0.55),
        (0.94, 66, 0.23, 0.3),
        (1.44, 64, 0.17, 0.8),
        (1.7, 57, 0.11, 0.35),
        (2.03, 55, 0.19, 0.65),
        (2.37, 62, 0.15, 0.3),
        (2.8, 69, 0.16, 0.7),
        (3.04, 66, 0.13, 0.45),
        (3.37, 62, 0.18, 0.55),
    ]:
        a = np.maximum(0, t - start)
        w = a * 2 * np.pi * 440 * 2 ** ((note - 69) / 12)
        env = (1 - np.exp(-a * 180)) * np.exp(-a * 4.0)
        sound = level * env * (np.sin(w) + 0.24 * np.sin(2 * w) + 0.1 * np.sin(3 * w))
        x += sound[:, None] * np.array([1 - 0.45 * pan, 0.55 + 0.45 * pan])
    x *= np.clip((4 - t[:, None]) * 5, 0, 1)
    return np.rint(32767 * x).astype("<i2")


def save_wav(path, samples, rate=48000):
    with wave.open(str(path), "wb") as f:
        f.setparams((samples.shape[1], 2, rate, 0, "NONE", "not compressed"))
        f.writeframes(samples.tobytes())


def fixture(folder):
    folder.mkdir(exist_ok=True, parents=True)
    if any(folder.iterdir()):
        raise FileExistsError("Choose a new or empty demo folder")
    generate(folder / "picture.mp4")
    clean = music()
    a = clean.copy()
    a[48000:60000] = 0
    a[120120:120122, 0] = [15000, -15000]
    save_wav(folder / "original.wav", a)
    save_wav(folder / "repaired.wav", clean)
    write_json(folder / "cut.otio", edit_list())
    project = folder / "vibefilm.json"
    write_json(
        project,
        dict(
            version=1,
            title="脉冲 · Pulse",
            video="picture.mp4",
            timeline="cut.otio",
            defaults=dict(language="zh"),
            tracks=[
                dict(id="original", label="测试原轨", wav="original.wav"),
                dict(id="repaired", label="修复对照", wav="repaired.wav"),
                dict(id="late", label="延后 125 ms", wav="repaired.wav", delay_ms=125),
            ],
        ),
    )
    return project


def ticket(result):
    return {k: result[k] for k in ("version", "source", "track", "sound_id", "window")} | dict(
        targets=[dict(start=24, end=30), dict(start=60, end=61)]
    )


def demo(folder):
    w = Workflow(fixture(folder))
    result = w.sound_audit("original", against="repaired", report=True)
    job = ticket(result)
    write_json(folder / "ticket.json", job)
    verdict = w.sound_verify(job, "repaired")
    write_json(folder / "verification.json", verdict)
    if not verdict["passed"]:
        raise RuntimeError(verdict)
    return folder / result["artifacts"]["sound.html"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    print(demo(parser.parse_args().folder))
