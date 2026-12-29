"""Patch keeps exact timing at rates Matroska's 1 ms ticks cannot hold (24, 30, 29.97)."""

from fractions import Fraction

import av
import flow_demo
import pytest

from vibefilm.media import fingerprint
from vibefilm.patch import container_for


def mov_encoder(rate):
    def encode(path, images, pcm=None):
        with path.open("xb") as out, av.open(out, mode="w", format="mp4") as mux:
            stream = mux.add_stream("ffv1", rate=rate)
            stream.width, stream.height, stream.pix_fmt = 640, 360, "bgr0"
            stream.time_base = 1 / rate
            if pcm is not None:
                sound = mux.add_stream("pcm_s16le", rate=48000)
                sound.layout = "stereo"
            for n, image in enumerate(images):
                frame = av.VideoFrame.from_image(image)
                frame.time_base, frame.pts = 1 / rate, n
                mux.mux(stream.encode(frame))
            if pcm is not None:
                for offset in range(0, len(pcm), 9600):
                    block = av.AudioFrame.from_ndarray(
                        pcm[offset : offset + 9600].reshape(1, -1), format="s16", layout="stereo"
                    )
                    block.sample_rate, block.pts = 48000, offset
                    block.time_base = Fraction(1, 48000)
                    mux.mux(sound.encode(block))
                mux.mux(sound.encode())
            mux.mux(stream.encode())

    return encode


@pytest.mark.parametrize("rate", [Fraction(24), Fraction(30), Fraction(30000, 1001)])
def test_patch_at_non_millisecond_rates(tmp_path, monkeypatch, rate):
    monkeypatch.setattr(flow_demo, "encode", mov_encoder(rate))
    w, job = flow_demo.fixture(tmp_path)
    assert w.video.at(1) == 1 / rate and container_for(w.video.at(1)) == ("mp4", ".mp4")
    original = fingerprint(w.source)
    job = dict(job, steps=[job["steps"][-1]])
    key = w.flow(job)["plan_id"]
    done = w.flow(job, key, allow_patch=True)
    assert done["status"] == "completed" and done["passed"], done
    step = done["steps"][0]
    assert step["facts"]["replaced_frames"] == 14 and not step["facts"]["unexpected_count"]
    rev = w.root / step["artifacts"]["revision.mkv"]
    assert rev.suffix == ".mp4" and rev.is_file() and fingerprint(w.source) == original


def test_millisecond_rates_keep_matroska():
    assert container_for(Fraction(1, 25)) == ("matroska", ".mkv")
    assert container_for(Fraction(1, 50)) == ("matroska", ".mkv")


def test_voiced_patch_at_29_97(tmp_path, monkeypatch):
    monkeypatch.setattr(flow_demo, "encode", mov_encoder(Fraction(30000, 1001)))
    w, job = flow_demo.fixture(tmp_path, voiced=True)
    job = dict(job, steps=[job["steps"][-1]])
    key = w.flow(job)["plan_id"]
    done = w.flow(job, key, allow_patch=True)
    assert done["status"] == "completed" and done["passed"], done
    audio = done["steps"][0]["facts"].get("audio") or {}
    rev = w.root / done["steps"][0]["artifacts"]["revision.mkv"]
    assert rev.suffix == ".mp4"
    assert audio["passed"] and audio["checked_samples"] == audio["samples"], done["steps"][0]["facts"]
