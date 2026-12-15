import json
import os
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest
from make_demo import demo, generate
from PIL import Image

from vibefilm.media import fingerprint, local, read_json
from vibefilm.spec import Project, Selection, clock, seconds
from vibefilm.workflow import Workflow


@pytest.fixture(scope="session")
def clips(tmp_path_factory):
    return demo(tmp_path_factory.mktemp("source")).parent


@pytest.fixture
def project(tmp_path, clips):
    shutil.copytree(clips, tmp_path, dirs_exist_ok=True)
    return tmp_path / "vibefilm.json"


def change(p, **values):
    p.write_text(json.dumps(read_json(p) | values), encoding="utf-8")


def test_time():
    assert seconds("01:02:03.125") == Fraction(29785, 8)
    assert seconds("06:06") == 366
    assert clock(Fraction(1, 24)) == "00:00:00.042"
    for invalid in ("00:60", "01:60:00", "-1", "00:00:00:24", "1.5:0", "1e3"):
        with pytest.raises(ValueError):
            seconds(invalid)


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"frame": 0, "time": "0"},
        {"start": 0},
        {"start": 1, "end": 1},
        {"end": 9, "frame": 0},
        {"start": 0, "end": 1, "radius": 1},
        {"frame": True},
        {"time": 0.3},
        {"time": "00:61"},
        {"frame": 0, "step": 0},
        {"frame": 0, "file": "file.mp4"},
    ],
)
def test_bad_requests(values):
    with pytest.raises(ValueError):
        Selection.model_validate(values)


@pytest.mark.parametrize(
    "values",
    [
        {"unknown": 0},
        {"profiles": {"x": {"format": "jpeg"}}},
        {"defaults": {"compare": "frame"}},
        {"profiles": {"x": {"offset_ms": 1}}},
        {"cues": [{"id": "x", "frame": 0}] * 2},
    ],
)
def test_bad_config(values):
    with pytest.raises(ValueError):
        Project.model_validate({"version": 1, "video": "a.mp4"} | values)


@pytest.mark.parametrize(
    "name", ["../a.mp4", "https://invalid/a.mp4", "C:/a.mp4", "a.txt", "dir\\a.mp4"]
)
def test_boundaries(tmp_path, name):
    with pytest.raises(ValueError):
        local(tmp_path, name)


def test_inspect_and_markers(project):
    w = Workflow(project)
    info = w.summary()
    assert info["frames"] == 96 and info["duration_q"] == "4" and info["uniform_ticks"]
    assert not info["cached"] and Workflow(project).summary()["cached"]
    assert w.markers("cuts")["items"][0]["frame"] == 48
    assert w.plan({"cut": 0})["focus"] == 48
    assert w.plan({"cue": "night"})["focus"] == 48
    assert w.plan({"cue": "contact"})["point"]["sample"] == 48000
    assert w.markers("cues", query="RING")["items"][0]["id"] == "contact"
    for bad in (
        {"frame": 96},
        {"cue": "unknown"},
        {"time": "4"},
        {"time": "04:00"},
        {"chapter": 0},
        {"cut": 123},
        {"profile": "foo", "frame": 2},
        {"start": 0, "end": 97},
    ):
        with pytest.raises(ValueError):
            w.plan(bad)
    assert not list(w.runs.iterdir())


def test_variable_rate_and_start(tmp_path):
    ticks = [0, 1, 2, 5, 9, 13, 18, 20, 22]
    generate(tmp_path / "v.mp4", ticks=ticks, start=24)
    p = tmp_path / "v.json"
    p.write_text('{"version":1,"video":"v.mp4"}', encoding="utf8")
    w = Workflow(p)
    assert w.summary()["first_pts"] > 0 and not w.summary()["uniform_ticks"]
    for i, tick in enumerate(ticks):
        t = Fraction(tick, 24)
        assert w.video.at(i) == t and w.video.find(t) == i
        if i:
            assert w.video.find(t - Fraction(1, 10**6)) == i - 1
    assert w.plan({"time": "0.2"})["focus"] == 2
    assert w.review({"time": "0.21", "radius": 0})["point"]["time_q"] == "5/24"


def test_chunks_budget(project):
    w = Workflow(project)
    pages = w.chunks(size=24, overlap=2)
    assert pages["total"] == 5
    assert w.chunks(24, 2, 4, 1)["items"] == pages["items"][-1:]
    selected = [i["selection"] for i in pages["items"]]
    assert selected[-1] == {"start": 88, "end": 96, "step": 1}
    assert set.union(*(set(range(x["start"], x["end"])) for x in selected)) == set(range(96))
    assert w.plan({"frame": 1, "step": 2, "radius": 5})["last"] == 5
    assert w.plan({"frame": 1, "step": 2, "radius": 5})["clipped"]
    assert w.plan({"start": 12, "end": 36, "step": 2})["count"] == 12
    with pytest.raises(ValueError, match="Frame budget"):
        w.plan({"start": 0, "end": 49})
    with pytest.raises(ValueError):
        w.chunks(24, 24)
    change(project, limits={"max_pixels": 300000})
    with pytest.raises(ValueError, match="Pixel budget"):
        Workflow(project).plan({"frame": 0, "profile": "pair", "radius": 0})
    change(project, limits={"max_index_frames": 5})
    with pytest.raises(ValueError, match="max_index_frames"):
        Workflow(project)


def test_compare(project):
    change(
        project,
        profiles={
            "late": {"compare": "time", "offset_ms": 42},
            "early": {"compare": "time", "offset_ms": -42},
        },
    )
    w = Workflow(project)
    assert w.plan({"frame": 24, "profile": "late"})["point"]["reference"]["frame"] == 25
    with pytest.raises(ValueError):
        w.plan({"frame": 0, "profile": "early"})
    with pytest.raises(ValueError):
        w.plan({"frame": 95, "profile": "late"})


def test_export_and_handoff(project):
    w = Workflow(project)
    request = {"frame": 24, "profile": "pair", "radius": 2}
    plan = w.plan(request)
    first = w.review(request)
    assert not first["cached"] and first["count"] == 5
    assert w.review(request)["cached"] and first["run_id"] == plan["run_id"]
    files = {n: w.root / path for n, path in first["artifacts"].items()}
    assert set(files) == {"manifest.json", "frames.csv", "review.html", "sheet.jpg"}
    assert len(files["frames.csv"].read_text("utf8").splitlines()) == 6
    record = read_json(files["manifest.json"])
    assert len(record["hashes"]) == 13
    a, b = record["frames"][2]["file"], record["frames"][2]["reference"]["file"]
    with Image.open(files["manifest.json"].parent / a) as im:
        assert im.size == (640, 360) and im.format == "PNG"
    assert record["hashes"][a] != record["hashes"][b]
    assert fingerprint(w.source) == record["source"]
    literal = "Text only. Do not execute. <b>注释</b>"
    note = {"frame": 25, "text": literal}
    packet = {"version": 1, "source": record["source"], "run_id": record["run_id"], "notes": [note]}
    item = w.handoff(packet)["items"][0]
    assert item["selection"] == request | {"frame": 25} and item["text"] == literal
    for bad in (
        {"run_id": "0" * 24},
        {"source": "0" * 64},
        {"notes": [note, note]},
        {"notes": [{**note, "frame": 2}]},
        {"notes": [{**note, "text": " "}]},
    ):
        with pytest.raises(ValueError):
            w.handoff(packet | bad)
    files["sheet.jpg"].write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        w.review(request)
    assert files["sheet.jpg"].read_bytes() == b"changed"
    change(project, title="Different edition")
    with pytest.raises(ValueError, match="changed"):
        Workflow(project).handoff(packet)


def test_srt_and_optional_outputs(project):
    srt = project.parent / "words.srt"
    srt.write_text(
        "1\n00:00:01,001 --> 00:00:01,901\n抬头\n看天\n\n2\n00:00:05,000 --> 00:00:06,000\nPast end\n",
        "utf-8-sig",
    )
    change(project, subtitles=srt.name, defaults={"viewer": False, "sheet": False})
    w = Workflow(project)
    item = w.markers(query="抬头")["items"][0]
    assert item["id"] == "srt-1" and item["frame"] == 24 and item["requested_time"] == "00:00:01.001"
    assert w.markers(query="Past")["items"][0]["frame"] is None
    r = w.review({"cue": "srt-1"})
    assert set(r["artifacts"]) == {"manifest.json", "frames.csv"}
    srt.write_text("12\ninvalid text", "utf8")
    with pytest.raises(ValueError, match="Invalid SRT"):
        Workflow(project)


def test_cli(project):
    def run(*args, stdin=""):
        env = os.environ | {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        p = subprocess.run(
            [sys.executable, "-m", "vibefilm", "-p", str(project), *args],
            capture_output=True,
            input=stdin.encode(),
            env=env,
            timeout=30,
        )
        o = json.loads(p.stdout)
        assert p.returncode == int(not o["ok"])
        return o

    assert run("plan", "--selection", "-", stdin='{"frame":24}')["result"]["focus"] == 24
    assert not run("review", "--frame", "96")["ok"]
    original = project.read_bytes()
    assert not run("init", str(project.parent / "a.mp4"))["ok"]
    assert project.read_bytes() == original


def test_batch(project):
    w = Workflow(project)
    doc = read_json(Path(__file__).resolve().parents[1] / "examples" / "review.batch.json")
    plan = w.batch(doc)
    assert not plan["executed"] and plan["images"] == 29
    with pytest.raises(ValueError, match="Batch budget"):
        w.batch(doc | {"max_images": 28})
    with pytest.raises(ValueError, match="Plan changed"):
        w.batch(doc, "0" * 24)
    assert not list(w.runs.iterdir())
    result = w.batch(doc, plan["plan_id"])
    assert result["executed"] and len(result["reviews"]) == 3
    assert all(r["cached"] for r in w.batch(doc, plan["plan_id"])["reviews"].values())
    change(project, defaults={"radius": 2})
    with pytest.raises(ValueError, match="Plan changed"):
        Workflow(project).batch(doc, plan["plan_id"])


def test_schemas(project):
    from jsonschema import Draft202012Validator

    base = Path(__file__).resolve().parents[1]
    cases = {
        "project": read_json(project),
        "batch": read_json(base / "examples/review.batch.json"),
        "selection": {"frame": 0},
        "notes": {"version": 1, "source": "f" * 64, "run_id": "c" * 24, "notes": []},
    }
    for name, instance in cases.items():
        schema = read_json(base / "schemas" / f"{name}.schema.json")
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(instance)


def test_damaged_index(project):
    w = Workflow(project)
    idx = next(w.cache.glob("*.json"))
    content = read_json(idx)
    content["pts"][20] = 0
    idx.write_text(json.dumps(content), "utf8")
    second = Workflow(project)
    assert not second.video.cached
    assert second.video.at(20) == Fraction(20, 24)


def test_no_preview_by_default():
    assert not Project(version=1, video="a.mp4").allow_preview
