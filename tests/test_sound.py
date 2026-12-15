"""Audio observations describe PCM events, not subjective quality."""

import base64
import json
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
import pytest
from jsonschema import Draft202012Validator
from sound_demo import fixture, music, save_wav, ticket

from vibefilm.audio import audio_plan
from vibefilm.media import read_json, write_json
from vibefilm.sound import load
from vibefilm.spec import SoundTicket, Span
from vibefilm.workflow import Workflow


@pytest.fixture
def project(tmp_path):
    return fixture(tmp_path)


def test_events_report_and_ticket(project):
    doc = read_json(project)
    doc["title"] = "</script><b>"
    write_json(project, doc)
    w = Workflow(project)
    a = w.sound_audit("original", against="repaired", report=True)
    assert a["tracks"][0]["counts"] == dict(quiet=1, jump=1, gap=0)
    q, j = a["tracks"][0]["items"]
    assert (q["kind"], q["start"], q["end"], q["duration_ms"]) == ("quiet", 24, 30, 250)
    assert (j["kind"], j["first_sample"], j["end_sample"]) == ("jump", 120121, 120122)
    assert j["location"]["shot"]["source_frame"] == 372
    assert not a["tracks"][1]["items"] and a["delay"]["b_later_ms"] == 0
    assert "clips" not in a and "clips" not in read_json(w.root / a["artifacts"]["sound.json"])
    html = (w.root / a["artifacts"]["sound.html"]).read_text("utf8")
    assert doc["title"] not in html and "@@DATA@@" not in html
    payload = json.loads(html.split('type="application/json">', 1)[1].split("</script>", 1)[0])
    assert payload["title"] == doc["title"] and payload["edges"] == list(range(0, 192001, 2000))
    assert base64.b64decode(payload["clips"][1]) == music().tobytes()
    job = ticket(a)
    schema = read_json(Path(__file__).resolve().parents[1] / "schemas/soundticket.schema.json")
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(job)
    out = w.sound_verify(job, "repaired")
    assert out["passed"] and out["whole_video"] and out["protected_samples"] == 178000
    assert [r["changed_samples"] for r in out["targets"]] == [12000, 2]
    assert not w.sound_verify(job | dict(targets=[job["targets"][0]]), "repaired")["passed"]


def test_offset_missing_and_ambiguous(project):
    w = Workflow(project)
    a = w.sound_audit("repaired", against="late")
    assert a["delay"]["b_later_ms"] == 125 and not a["tracks"][1]["complete"]
    assert a["tracks"][1]["counts"] == dict(quiet=0, jump=0, gap=1)
    assert a["tracks"][1]["items"][0]["end_sample"] == 6000
    assert w.sound_audit("late", against="repaired")["delay"]["b_later_ms"] == -125
    with pytest.raises(ValueError, match="coverage"):
        w.sound_verify(ticket(a), "late")
    assert w.sound_audit("repaired", start=3, end=22, against="late")["delay"] is None
    with pytest.raises(ValueError, match="outside review window"):
        w.sound_audit("late", end=3)
    save_wav(w.root / "repaired.wav", np.zeros_like(music()))
    b = w.sound_audit("repaired", against="late")
    assert b["delay"] is None
    assert b["tracks"][1]["items"][1]["first_sample"] == 6000
    with pytest.raises(ValueError, match="Stale"):
        w.sound_verify(ticket(a), "original")


def test_repeated_peaks_ambiguous(project):
    wave = np.zeros_like(music())
    wave[::4800] = 16000
    save_wav(project.parent / "repaired.wav", wave)
    assert Workflow(project).sound_audit("repaired", against="late")["delay"] is None


def test_one_sample_outside_and_window_scope(project):
    w = Workflow(project)
    a = w.sound_audit("original", start=20, end=70)
    job = ticket(a)
    assert a["start_sample"] == 40000 and a["tracks"][0]["items"][0]["first_sample"] == 48000
    b = music()
    b[0, 1] += 1
    save_wav(w.root / "repaired.wav", b)
    verdict = w.sound_verify(job, "repaired")
    assert verdict["passed"] and not verdict["whole_video"] and verdict["checked_samples"] == 100000
    b[60000, 1] += 1
    save_wav(w.root / "repaired.wav", b)
    verdict = w.sound_verify(job, "repaired")
    assert not verdict["passed"] and verdict["unexpected_count"] == 1
    assert verdict["unexpected_sample"] == [dict(sample=60000, frame=30)]


def test_edge_jump_and_no_change(project):
    w = Workflow(project)
    job = ticket(w.sound_audit("original"))
    b = music()
    b[59996:60000, 1] = [8000, 16000, 24000, 32767]
    save_wav(w.root / "repaired.wav", b)
    v = w.sound_verify(job, "repaired")
    assert not v["passed"] and not v["unexpected_count"]
    assert v["remaining_sample"] == [dict(kind="jump", start=30, end=31)]
    save_wav(w.root / "repaired.wav", music())
    job["targets"].append(dict(start=80, end=81))
    v = w.sound_verify(job, "repaired")
    assert not v["passed"] and v["targets"][-1]["changed_samples"] == 0


def test_thresholds_signed_full_scale_and_cap(project):
    w = Workflow(project)
    job = ticket(w.sound_audit("original"))
    doc = read_json(project)
    doc["sound"] = dict(quiet_ms=500, jump=1.9)
    write_json(project, doc)
    w = Workflow(project)
    assert not w.sound_audit("original")["tracks"][0]["items"]
    with pytest.raises(ValueError, match="Stale"):
        w.sound_verify(job, "repaired")
    b = music()
    b[0::1200, 0] = -32768
    b[1::1200, 0] = 32767
    save_wav(w.root / "repaired.wav", b)
    events = w.sound_audit("repaired")["tracks"][0]
    assert events["peak"] == 1 and events["counts"]["jump"] == 160
    assert events["truncated"] and len(events["items"]) == 100
    assert events["items"][0]["first_sample"] == 1 and events["items"][0]["value"] > 1.99


def test_format_limits_and_ticket_validation(project):
    doc = read_json(project)
    doc["limits"] = dict(max_audio_seconds=1)
    write_json(project, doc)
    w = Workflow(project)
    job = ticket(w.sound_audit("original"))
    for bad in [
        dict(targets=[]),
        dict(targets=job["targets"][::-1]),
        dict(window=dict(start=25, end=65)),
        dict(extra=1),
        dict(targets=[dict(start=0, end=4), dict(start=3, end=6)]),
    ]:
        with pytest.raises(ValueError):
            SoundTicket.model_validate(job | bad)
    with pytest.raises(ValueError, match="max_audio"):
        w.sound_audit("original", report=True)
    with pytest.raises(ValueError, match="60 seconds"):
        audio_plan(w.root, w.video, w.config, [dict(time_q="0", end_q="61")], scan=True)
    for kwargs in [
        dict(track="original", against="original"),
        dict(track="original", end=97),
        dict(track="file.wav"),
        dict(track="original", start=48, end=48),
    ]:
        with pytest.raises(ValueError):
            w.sound_audit(**kwargs)
    for pcm, rate in [(music()[:, :1], 48000), (music(), 44100)]:
        save_wav(w.root / "repaired.wav", pcm, rate)
        with pytest.raises(ValueError, match="matching rates"):
            w.sound_verify(job, "repaired")


def test_same_aac_samples_at_different_window_starts(tmp_path):
    """AAC noise reconstruction depends on the decoder's history, even after seconds of preroll."""
    p = tmp_path / "vibefilm.json"
    rng = np.random.default_rng(900)
    with av.open(str(tmp_path / "mux.mp4"), "w") as obj:
        v = obj.add_stream("mpeg4", rate=25)
        v.width = 128
        v.height = 72
        v.pix_fmt = "yuv420p"
        a = obj.add_stream("aac", rate=48000)
        a.layout = "stereo"
        a.bit_rate = 96000
        for i in range(100):
            frame = av.VideoFrame.from_ndarray(np.zeros((72, 128, 3), np.uint8), format="rgb24")
            frame.pts = i
            frame.time_base = Fraction(1, 25)
            for packet in v.encode(frame):
                obj.mux(packet)
            data = rng.normal(0, 0.1, (2, 1920)).astype("float32")
            sound = av.AudioFrame.from_ndarray(data, format="fltp", layout="stereo")
            sound.sample_rate = 48000
            sound.time_base = Fraction(1, 48000)
            sound.pts = 1920 * i
            for packet in a.encode(sound):
                obj.mux(packet)
        for stream in (v, a):
            for packet in stream.encode():
                obj.mux(packet)
    write_json(p, dict(version=1, video="mux.mp4", tracks=[dict(id="mix", stream=0)]))
    w = Workflow(p)
    all_samples = load(w, "mix", Span(start=0, end=100))
    part = load(w, "mix", Span(start=78, end=97))
    assert part.complete and all_samples.complete
    assert np.array_equal(all_samples.pcm[78 * 1920 : 97 * 1920], part.pcm)


def test_vfr_native_rate_and_shifted_coverage(tmp_path):
    from make_demo import generate

    ticks = [0, 1, 2, 5, 9, 13, 18, 20, 22]
    generate(tmp_path / "shift.mp4", ticks=ticks, start=24)
    p = tmp_path / "vibefilm.json"
    write_json(
        p,
        dict(
            version=1,
            video="shift.mp4",
            tracks=[dict(id="short", wav="short.wav", at_frame=3, delay_ms=-10)],
        ),
    )
    save_wav(tmp_path / "short.wav", np.zeros((11025, 1), dtype="<i2"), 44100)
    w = Workflow(p)
    data = w.sound_audit("short", start=1, end=8)
    assert data["start_sample"] == round(Fraction(44100, 24))
    assert data["samples"] == round(Fraction(22 * 44100, 24)) - data["start_sample"]
    left, quiet, right = data["tracks"][0]["items"]
    assert [left["kind"], quiet["kind"], right["kind"]] == ["gap", "quiet", "gap"]
    assert quiet["start"] == 2 and quiet["end"] == 5
    assert quiet["first_sample"] == round((Fraction(5, 24) - Fraction(1, 100)) * 44100)
    assert left["end_sample"] == quiet["first_sample"] and right["first_sample"] == quiet["end_sample"]
    assert quiet["duration_ms"] == 250
