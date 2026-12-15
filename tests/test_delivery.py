"""Regression checks for explicit audio delivery and scoped handoff."""

import hashlib
import json
import wave
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pytest
from flow_demo import fixture
from jsonschema import Draft202012Validator
from make_demo import demo
from sound_demo import save_wav

from vibefilm import patch
from vibefilm.media import fingerprint, read_json, write_json
from vibefilm.spec import Packet
from vibefilm.workflow import Workflow


def patch_only(job):
    return dict(version=1, steps=[job["steps"][-1]])


def test_voiced_patch_and_packet_resume(tmp_path):
    w, job = fixture(tmp_path, voiced=True)
    original = fingerprint(w.source)
    plan = w.flow(job)
    last = plan["steps"][-1]
    assert last["audio_bytes"] == 921600 and last["audio"]["track"] == "mix"
    assert plan["steps"][1]["audio_bytes"] == 192000
    with pytest.raises(ValueError, match="budget"):
        w.flow(job | dict(max_audio_bytes=plan["cost"]["audio_bytes"] - 1))
    key = plan["plan_id"]
    wait = w.flow(job, key)
    assert wait["status"] == "awaiting_approval" and not list(w.workspace.rglob("*.mkv"))
    result = Workflow(w.project).flow(job, key, allow_patch=True, desk=True)
    assert result["passed"] and result["completed"] == 4
    item = result["steps"][-1]
    audio = item["facts"]["audio"]
    assert audio["passed"] and audio["checked_samples"] == 230400 and audio["channels"] == 2
    assert audio["pcm_sha256"] == audio["decoded_sha256"] == last["audio"]["pcm_sha256"]
    assert item["facts"]["protected_frames"] == 106 and item["facts"]["unexpected_count"] == 0
    assert fingerprint(w.source) == original
    assert (w.root / item["artifacts"]["revision.mkv"]).exists()
    assert w.flow(job, key, allow_patch=True)["attempts"] == 4
    (w.root / result["steps"][1]["artifacts"]["evidence.zip"]).write_bytes(b"broken")
    with pytest.raises(ValueError, match="artifacts changed"):
        w.flow(job, key)


def test_patch_needs_explicit_complete_track(tmp_path):
    w, job = fixture(tmp_path, voiced=True)
    job = patch_only(job)
    step = job["steps"][0]
    del step["audio_track"]
    with pytest.raises(ValueError, match="audio_track"):
        w.flow(job)
    step["audio_track"] = "score"
    with pytest.raises(ValueError, match="full coverage"):
        w.flow(job)
    step["audio_track"] = "unknown"
    with pytest.raises(ValueError, match="configured"):
        w.flow(job)
    assert not list(w.workspace.rglob("*.mkv"))


def test_external_mono_track_and_drift(tmp_path):
    w, job = fixture(tmp_path)
    job = patch_only(job)
    job["steps"][0]["audio_track"] = "score"
    rate = 44100
    # The track extends beyond the final frame and must not lengthen the video.
    samples = (np.arange(5 * rate) % 12001).astype("<i2").reshape(-1, 1)
    save_wav(tmp_path / "score.wav", samples, rate)
    before = w.flow(job)["plan_id"]
    samples[100] += 1
    save_wav(tmp_path / "score.wav", samples, rate)
    with pytest.raises(ValueError, match="Plan changed"):
        w.flow(job, before, allow_patch=True)
    res = w.flow(job, w.flow(job)["plan_id"], allow_patch=True)
    assert res["passed"], res
    snd = res["steps"][0]["facts"]["audio"]
    assert snd["channels"] == 1 and snd["rate"] == rate
    assert snd["decoded_sha256"] == hashlib.sha256(samples[:211680]).hexdigest()


def test_one_sample_breaks_publish(tmp_path, monkeypatch):
    w, job = fixture(tmp_path, voiced=True)
    job = patch_only(job)
    real = patch.encode

    def wrong(w, hashes, dest, clip):
        clip.pcm[-1, 1] ^= 1  # Even an in-place encoder bug must not change the baseline.
        real(w, hashes, dest, clip)

    monkeypatch.setattr(patch, "encode", wrong)
    result = w.flow(job, w.flow(job)["plan_id"], allow_patch=True)
    assert result["status"] == "rejected" and result["passed"] is False
    facts = result["steps"][0]["facts"]
    assert facts["unexpected_count"] == 0 and not facts["audio"]["passed"]
    assert not list(w.workspace.rglob("*.mkv"))


@pytest.fixture
def review(tmp_path):
    project = demo(tmp_path)
    data = read_json(project)
    data["title"] = "PRIVATE_PROJECT_TITLE"
    data["tracks"][0]["label"] = "PRIVATE_STEM_LABEL"
    data["tracks"][0]["id"] = "privateStem"
    write_json(project, data)
    return Workflow(project)


def request(**values):
    return (
        dict(
            version=1,
            tracks=["privateStem"],
            selection=dict(frame=24, radius=4, step=2, profile="studio"),
            question="Compare the motion.",
        )
        | values
    )


@pytest.mark.parametrize(
    "change",
    [
        dict(tracks=["one", "one"]),
        dict(tracks=["one", "two", "three"]),
        dict(tracks=["other.wav"]),
        dict(question="   "),
        dict(max_bytes=25000000),
        dict(url="not accepted"),
        dict(question="q" * 601),
    ],
)
def test_packet_schema(change):
    with pytest.raises(ValueError):
        Packet.model_validate(request(**change))


def test_no_implicit_tracks(review):
    w = review
    job = request(tracks=[])
    del job["tracks"]
    with pytest.raises(ValueError):
        w.packet(job)
    job["tracks"] = []
    p = w.packet(job)
    assert p["tracks"] == {} and not p["audio_bytes"] and p["audio_window"] is None
    assert not (w.workspace / "packets").exists()
    out = w.packet(job, p["plan_id"])
    assert w.reference is None
    with ZipFile(w.root / out["artifacts"]["evidence.zip"]) as z:
        assert not any(n.startswith("B_") or n.endswith(".wav") for n in z.namelist())
        assert json.loads(z.read("manifest.json"))["tracks"] == {}
    assert not list(w.runs.iterdir())


def test_exact_evidence_and_private_metadata(review):
    w = review
    job = request(tracks=["privateStem", "hit"], question="测试 </script><script>bad()</script>")
    plan = w.packet(job)
    assert plan["frames"] == [20, 22, 24, 26, 28] and plan["audio_window"] == {"start": 20, "end": 29}
    assert plan["tracks"] == {"T1": "privateStem", "T2": "hit"}
    with pytest.raises(ValueError, match="plan changed"):
        w.packet(request(), plan["plan_id"])
    out = w.packet(job, plan["plan_id"])
    assert w.packet(job, plan["plan_id"]) == out
    path = w.root / out["artifacts"]["evidence.zip"]
    assert fingerprint(path) == out["sha256"] and out["zip_bytes"] == path.stat().st_size
    html = (w.root / out["artifacts"]["packet.html"]).read_text("utf8")
    assert "<script>bad()" not in html and "default-src 'none'" in html
    with ZipFile(path) as z:
        assert set(z.namelist()) == {"manifest.json", "prompt.txt", "notes.json", "T1.wav", "T2.wav"} | {
            f"A_{n:08d}.png" for n in plan["frames"]
        }
        manifest = json.loads(z.read("manifest.json"))
        for filename, sha in manifest["hashes"].items():
            assert hashlib.sha256(z.read(filename)).hexdigest() == sha
        for text in [html, z.read("manifest.json").decode()]:
            for private in (
                str(w.root),
                "PRIVATE_PROJECT_TITLE",
                "privateStem",
                "PRIVATE_STEM_LABEL",
                "mix.wav",
                w.video.sha,
            ):
                assert private not in text
        assert manifest["frames"][2]["samples"]["T2"] == [8000, 10000]
        with (
            wave.open(BytesIO(z.read("T2.wav")), "rb") as wav,
            wave.open(str(w.root / "hit.wav"), "rb") as src,
        ):
            assert wav.getnframes() == 18000
            src.setpos(40000)
            assert wav.readframes(18000) == src.readframes(18000)
        reply = json.loads(z.read("notes.json"))
    reply["notes"] = [dict(frame=24, track="T1", text="Review the onset")]
    for model, instance in [("packet", job), ("packetnotes", reply)]:
        schema = read_json(Path(__file__).resolve().parents[1] / f"schemas/{model}.schema.json")
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(instance)
    item = w.packet_notes(reply)["items"][0]
    assert item["track"] == "privateStem" and item["samples"] == [48000, 50000]
    a = reply["notes"][0]
    for notes in ([a, a], [a | dict(frame=21)], [a | dict(track="hit")], [a | dict(track="T3")]):
        with pytest.raises(ValueError):
            w.packet_notes(reply | dict(notes=notes))
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="artifacts changed"):
        w.packet_notes(reply)
    with pytest.raises(ValueError, match="artifacts changed"):
        w.packet(job, plan["plan_id"])


def test_packet_caps_and_alignment(review):
    w = review
    with pytest.raises(ValueError, match="full coverage"):
        w.packet(request(selection=dict(frame=3, radius=2), tracks=["late"]))
    with pytest.raises(ValueError, match="budget"):
        w.packet(request(max_bytes=1024))
    small = request(max_bytes=1024, tracks=[])
    key = w.packet(small)["plan_id"]
    with pytest.raises(ValueError, match="budget"):
        w.packet(small, key)
    assert not list((w.workspace / "packets").iterdir())
    with pytest.raises(ValueError, match="configured"):
        w.packet(request(tracks=["missing"]))
    with pytest.raises(ValueError):
        w.packet_notes(dict(version=1, packet_id="0" * 24, notes=[]))


def test_feedback_binds_audio_and_configuration(review):
    w = review
    key = w.packet(request())["plan_id"]
    w.packet(request(), key)
    notes = dict(version=1, packet_id=key, notes=[])
    p = w.root / "mix.wav"
    data = bytearray(p.read_bytes())
    data[96044] ^= 1
    p.write_bytes(data)
    with pytest.raises(ValueError, match="changed"):
        w.packet_notes(notes)
    with pytest.raises(ValueError, match="plan changed"):
        w.packet(request(), key)


def test_packet_cli_reloads_project(review, monkeypatch, capsys):
    import sys

    from vibefilm.cli import main

    w = review
    job = request(selection=dict(frame=0, radius=2), tracks=[])
    path = w.root / "check.packet.json"
    write_json(path, job)

    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["vibefilm", "-p", str(w.project), *map(str, args)])
        rc = main()
        return rc, json.loads(capsys.readouterr().out)

    rc, p = cli("packet", path)
    assert not rc and p["result"]["clipped"]
    key = p["result"]["plan_id"]
    assert cli("packet", path, "--execute", "stale")[0] == 1
    rc, result = cli("packet", path, "--execute", key)
    assert not rc and result["result"]["executed"]
    data = dict(version=1, packet_id=key, notes=[dict(frame=0, text="inspect")])
    reply = w.root / "packet-notes.json"
    write_json(reply, data)
    assert cli("packet-notes", reply)[1]["result"]["items"][0]["frame"] == 0
    write_json(w.project, read_json(w.project) | dict(title="Another project"))
    with pytest.raises(ValueError, match="changed"):
        w.packet_notes(data)
    assert cli("packet-notes", reply)[0] == 1
