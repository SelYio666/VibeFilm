"""Regression cases for native-rate evidence, timeline offsets and ROI handoff."""

import json
import struct
import wave
from fractions import Fraction

import av
import pytest
from make_demo import demo
from PIL import Image

from vibefilm.media import read_json
from vibefilm.spec import Note, Project
from vibefilm.workflow import Workflow


@pytest.fixture
def project(tmp_path):
    return demo(tmp_path)


def change(project, **new):
    project.write_text(json.dumps(read_json(project) | new), encoding="utf8")
    return Workflow(project)


def packet(w, run, note):
    return dict(version=1, source=w.video.sha, run_id=run["run_id"], notes=[note])


def pcm(w, run, n):
    with wave.open(str(w.root / run["artifacts"][f"track_{n:02d}.wav"]), "rb") as f:
        assert f.getsampwidth() == 2
        return f.readframes(f.getnframes())


def test_studio(project):
    w = Workflow(project)
    q = {"cue": "contact", "profile": "studio"}
    plan = w.plan(q)
    assert plan["tracks"] == ["mix", "hit", "late"] and plan["comparable"]
    assert plan["audio_bytes"] == 74000 * 2 * 3
    run = w.review(q)
    assert run["run_id"] == plan["run_id"] and w.review(q)["cached"]
    hit = pcm(w, run, 1)
    late = pcm(w, run, 2)
    assert len(hit) == 148000 and hit[:72000] == bytes(72000) and hit[72000:72002] != bytes(2)
    assert late == bytes(12000) + hit[:-12000]
    page = (w.root / run["artifacts"]["review.html"]).read_text("utf8")
    assert "new AudioContext()" in page and "@@DESK@@" not in page and '"clips":{"track_00.wav"' in page
    note = {"frame": 24, "track": "hit", "region": {"x0": 0.4, "y0": 0.33, "x1": 0.6, "y1": 0.68}}
    obj = packet(w, run, note)
    item = w.handoff(obj)["items"][0]
    assert item["selection"] == q and item["track"] == "hit" and item["region"] == note["region"]
    assert item["evidence"]["box_xyxy"] == [256, 118, 384, 245]
    assert 0.01 < item["evidence"]["changed_fraction"] < 0.4
    with pytest.raises(ValueError, match="Track outside"):
        w.handoff(packet(w, run, note | {"track": "not-in-review"}))
    (w.root / run["artifacts"]["track_01.wav"]).write_bytes(b"bad")
    with pytest.raises(ValueError, match="audio changed"):
        w.handoff(obj)
    with pytest.raises(ValueError, match="artifacts changed"):
        w.review(q)


def test_stem_change(project):
    w = Workflow(project)
    q = {"frame": 24, "profile": "studio", "radius": 1}
    run = w.review(q)
    stem = w.root / "hit.wav"
    body = stem.read_bytes()
    stem.write_bytes(body[:-2] + b"\x01\x01")
    assert w.plan(q)["run_id"] != run["run_id"]
    with pytest.raises(ValueError, match="changed"):
        w.handoff(packet(w, run, {"frame": 24, "text": "test"}))


def test_anchor_native_stereo_and_negative_delay(project):
    track = {"id": "n", "wav": "n.wav", "at_frame": 24, "delay_ms": -100}
    sample = struct.pack("<hh", 1200, -2800)
    with wave.open(str(project.parent / "n.wav"), "wb") as f:
        f.setparams((2, 2, 44100, 0, "NONE", "not compressed"))
        f.writeframes(sample * 441)
    w = change(project, tracks=[track])
    run = w.review({"start": 18, "end": 27, "profile": "studio"})
    first = round(0.15 * 44100)
    buf = pcm(w, run, 0)
    assert buf[: first * 4] == bytes(first * 4)
    assert buf[first * 4 : (first + 441) * 4] == sample * 441
    assert not any(buf[(first + 441) * 4 :])
    assert len(buf) == 4 * (round(Fraction(27, 24) * 44100) - round(Fraction(18, 24) * 44100))
    with pytest.raises(ValueError, match="outside review"):
        w.plan({"frame": 0, "profile": "studio"})


def test_movie_with_different_stream_origins(tmp_path):
    # The first video PTS is 1s. A known pulse at container 1.100s belongs to frame 2.
    with av.open(str(tmp_path / "shift.mov"), "w") as obj:
        v = obj.add_stream("mpeg4", rate=25)
        v.width = 160
        v.height = 90
        v.pix_fmt = "yuv420p"
        v.codec_context.time_base = Fraction(1, 25)
        a = obj.add_stream("pcm_s16le", rate=48000)
        a.layout = "mono"
        for i in range(20):
            f = av.VideoFrame.from_image(Image.new("RGB", (160, 90)))
            f.pts = 25 + i
            f.time_base = Fraction(1, 25)
            for x in v.encode(f):
                obj.mux(x)
            b = av.AudioFrame(format="s16", layout="mono", samples=1920)
            b.sample_rate = 48000
            b.pts = 52800 + 1920 * i
            b.time_base = Fraction(1, 48000)
            b.planes[0].update((struct.pack("<h", 15000) if not i else bytes(2)) + bytes(3838))
            for x in a.encode(b):
                obj.mux(x)
        for st in [v, a]:
            for x in st.encode(None):
                obj.mux(x)
    p = tmp_path / "project.json"
    cfg = {
        "version": 1,
        "video": "shift.mov",
        "tracks": [{"id": "main", "stream": 0}, {"id": "early", "stream": 0, "delay_ms": -50}],
        "defaults": {"listen": True, "viewer": False, "sheet": False},
    }
    p.write_text(json.dumps(cfg), "utf8")
    w = Workflow(p)
    assert w.video.pts[0] * w.video.unit == 1
    run = w.review({"start": 0, "end": 10})
    for i, offset in enumerate([4800, 2400]):
        buf = pcm(w, run, i)
        assert len(buf) == 38400
        assert buf == bytes(offset * 2) + struct.pack("<h", 15000) + bytes(38400 - offset * 2 - 2)
    assert w.plan({"time": "0.100"})["focus"] == 2


def test_audio_policy(project):
    w = change(project, limits={"max_audio_seconds": 1})
    assert not w.plan({"frame": 24, "profile": "pair"})["tracks"]
    with pytest.raises(ValueError, match="max_audio_seconds"):
        w.plan({"start": 0, "end": 90, "step": 20, "profile": "studio"})
    for path in ["../n.wav", "n.mp4", "https://invalid/n.wav"]:
        w = change(project, tracks=[{"id": "n", "wav": path}])
        with pytest.raises(ValueError):
            w.plan({"frame": 24, "profile": "studio", "radius": 2})
    w = change(project, tracks=[{"id": "m", "stream": 0}])
    with pytest.raises(ValueError, match="not present"):
        w.plan({"frame": 24, "profile": "studio", "radius": 2})
    assert not list(w.runs.iterdir())


@pytest.mark.parametrize(
    "tracks",
    [
        [],
        [{"id": "x"}],
        [{"id": "x", "stream": 0, "wav": "x.wav"}],
        [{"id": "x", "stream": 0, "at_frame": 0}],
        [{"id": "x", "stream": 0}] * 2,
    ],
)
def test_invalid_track_specs(tracks):
    with pytest.raises(ValueError):
        Project(version=1, video="a.mp4", defaults={"listen": True}, tracks=tracks)


@pytest.mark.parametrize(
    "coords", [(0, 0, 0, 1), (0.2, 0.3, 0.4, 0.1), (-0.01, 0, 0.2, 1), (0, 0, 1, 1.01)]
)
def test_reject_invalid_region(coords):
    with pytest.raises(ValueError):
        Note(frame=2, text="x", region=dict(zip(("x0", "y0", "x1", "y1"), coords, strict=True)))


def test_tampered_image_and_silent_mode(project):
    w = Workflow(project)
    run = w.review({"frame": 24, "radius": 0})
    assert not run["tracks"] and not any(k.endswith(".wav") for k in run["artifacts"])
    notes = packet(w, run, {"frame": 24, "text": "Recheck"})
    assert w.handoff(notes)["items"][0]["evidence"]["box_xyxy"] == [0, 0, 640, 360]
    (w.root / run["artifacts"]["manifest.json"]).with_name(run["point"]["file"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="image changed"):
        w.handoff(notes)
