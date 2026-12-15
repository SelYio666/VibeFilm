"""Candidate quality, source coordinates, scoped repair and side-effect checks."""

import json
import shutil
from fractions import Fraction
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from make_demo import generate
from PIL import Image
from repair_demo import damaged, demo, draw, encode

from vibefilm.media import fingerprint, read_json, write_json
from vibefilm.spec import Project
from vibefilm.workflow import Workflow


@pytest.fixture(scope="module")
def ridge(tmp_path_factory):
    return demo(tmp_path_factory.mktemp("ridge"))


@pytest.fixture
def project(tmp_path, ridge):
    for f in ridge.parent.iterdir():
        if f.is_file():
            shutil.copyfile(f, tmp_path / f.name)
    return tmp_path / ridge.name


def change(p, **items):
    write_json(p, read_json(p) | items)
    return Workflow(p)


def ticket(w, *pairs):
    hit = w.locate(0)
    return dict(
        version=1,
        source=w.video.sha,
        audit_id=hit["audit_id"],
        targets=[dict(start=a, end=b) for a, b in pairs],
    )


def test_audit_demo(ridge):
    w = Workflow(ridge)
    r = w.audit()
    assert r["counts"] == dict(black=1, flash=1, hold=1, ignored=1)
    assert [(x["kind"], x["start"], x["end"]) for x in r["items"]] == [
        ("black", 19, 20),
        ("flash", 73, 74),
        ("hold", 33, 45),
    ]
    assert w.markers("cuts")["total"] >= 1
    assert r["items"][2]["context"] == [32, 38, 45]
    assert r["items"][1]["location"]["shot"]["local_frame"] == 13
    for i, item in enumerate(r["items"]):
        assert w.audit(i, 1)["items"] == [item]
        assert w.plan(item["selection"])["focus"] == item["location"]["frame"]
    assert w.audit(1, 2)["items"] == r["items"][1:]
    assert w.audit(3)["items"] == []
    assert w.audit(kind="flash")["items"] == [r["items"][1]]
    assert w.audit(1, kind="hold")["items"] == []
    assert w.locate(60)["nearest_cue"] == dict(id="summit", frame=60, delta=0)
    with pytest.raises(ValueError, match="outside"):
        w.locate(-1)
    with pytest.raises(ValueError, match="empty directory"):
        demo(w.root)


def test_cached_thresholds_without_cuts(project):
    w = change(project, scan=dict(cuts=False), audit=dict(hold_frames=12))
    assert not w.summary()["cuts"] and w.audit()["counts"]["hold"] == 2
    strict = change(project, audit=dict(hold_frames=14))
    assert strict.summary()["cached"] and strict.audit()["counts"]["hold"] == 0
    assert strict.audit()["total"] == 2
    with pytest.raises(ValueError, match="Stale"):
        strict.repair_plan(ticket(w, (1, 2)))
    # Partial ignore does not hide a longer issue.
    assert change(project, audit=dict(ignore=[dict(start=34, end=45)])).audit()["counts"]["hold"] == 2


def test_source_map_and_gaps(project):
    shots = [
        dict(id="slow", source="prop", start=2, end=7, step_den=2),
        dict(id="back", source="prop", start=7, end=10, step_num=-2, source_start=4),
        dict(id="pose", source="ink", start=12, end=17, step_num=0, source_start=88),
    ]
    w = change(project, shots=shots)
    assert w.locate(0)["shot"] is None
    assert w.locate(3)["shot"]["source_q"] == "1/2"
    assert w.locate(3)["shot"]["source_frame"] is None
    assert w.locate(9)["shot"]["source_frame"] == 0
    assert w.locate(10)["shot"] is None
    assert w.locate(16)["shot"]["source_frame"] == 88
    job = ticket(w, (0, 13), (13, 18), (119, 120))
    plan = w.repair_plan(job)
    assert [(s["start"], s["end"]) for s in plan["segments"]] == [
        (0, 2),
        (2, 7),
        (7, 10),
        (10, 12),
        (12, 13),
        (13, 17),
        (17, 18),
        (119, 120),
    ]
    assert plan["protected_neighbors"] == [18, 118] and not plan["fully_mapped"]
    with pytest.raises(ValueError, match="Stale"):
        change(project, shots=[]).repair_plan(job)


@pytest.mark.parametrize(
    "bad",
    [
        dict(shots=[dict(id="a", start=0, end=2, source="x", step_num=-1)]),
        dict(shots=[dict(id="x", start=0, end=5, source="a"), dict(id="x", start=5, end=7, source="b")]),
        dict(shots=[dict(id="x", start=0, end=5, source="a"), dict(id="y", start=4, end=7, source="b")]),
        dict(audit=dict(hold_frames=1)),
        dict(audit=dict(return_max=0.5)),
        dict(audit=dict(ignore=[dict(start=5, end=5)])),
    ],
)
def test_bad_spec(bad):
    with pytest.raises(ValueError):
        Project.model_validate(dict(version=1, video="a.mp4") | bad)


def test_bad_bounds(project):
    w = Workflow(project)
    for opts in [
        dict(kind="unknown"),
        dict(limit=0),
        dict(offset=-2),
        dict(report=True, limit=31),
        dict(compare=True),
    ]:
        with pytest.raises(ValueError):
            w.audit(**opts)
    for pair in [((1, 3), (2, 8)), ((1, 121),), ((3, 4), (1, 2)), ()]:
        with pytest.raises(ValueError):
            w.repair_plan(ticket(w, *pair))
    with pytest.raises(ValueError, match="Stale"):
        w.verify(ticket(w, (19, 20)) | dict(source="0" * 64))
    with pytest.raises(ValueError, match="outside"):
        change(project, audit=dict(ignore=[dict(start=119, end=121)]))


def test_offline_budget_and_text(project):
    label = "</script><b>Hello!</b>"
    w = change(project, title=label, limits=dict(max_frames=9))
    report = w.audit(report=True)
    page = (w.root / report["artifacts"]["audit.html"]).read_text("utf8")
    assert label not in page and r"\u003c/script>" in page and "@@DATA@@" not in page
    assert "images" not in report and read_json(w.root / report["artifacts"]["audit.json"]) == w.audit()
    with pytest.raises(ValueError, match="budget"):
        w.audit(report=True, compare=True)
    ab = w.audit(report=True, compare=True, limit=1)
    assert ab["reference"] == fingerprint(w.ref)
    assert '"B19":' in (w.root / ab["artifacts"]["audit.html"]).read_text("utf8")


def test_full_black_and_edges(tmp_path):
    p = tmp_path / "v.json"
    encode(tmp_path / "a.mkv", [Image.new("RGB", (640, 360), "black")] * 14)
    write_json(p, dict(version=1, video="a.mkv"))
    w = Workflow(p)
    (hit,) = w.audit(report=True)["items"]
    assert hit["kind"] == "black" and hit["priority"] == 3 and hit["context"] == [None, 6, None]
    assert Fraction(hit["duration_q"]) == w.video.duration
    assert change(p, audit=dict(ignore=[dict(start=0, end=14)])).audit(report=True)["total"] == 0


def test_verified_lossless_repair(project):
    w = Workflow(project)
    job = read_json(w.root / "repair.json")
    schema = read_json(Path(__file__).resolve().parents[1] / "schemas" / "repair.schema.json")
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(job)
    contract = w.repair_plan(job)
    assert contract["fully_mapped"] and contract["protected_neighbors"] == [18, 20, 32, 45, 72, 74]
    check = w.verify(job)
    assert check["passed"] and [row["changed"] for row in check["targets"]] == [1, 12, 1]
    assert check["protected_frames"] == 106 and check["unexpected_count"] == 0
    assert check["plan_id"] == contract["plan_id"] and check["remaining_count"] == 0
    assert fingerprint(w.source) == job["source"]


def test_one_protected_pixel_changed(project):
    def render(n):
        im = draw(n) if n == 19 else damaged(n)
        if n == 20:
            im.putpixel((632, 341), (1, 2, 3))
        return im

    encode(project.parent / "bad.mkv", (render(n) for n in range(120)))
    w = change(project, reference="bad.mkv")
    check = w.verify(ticket(w, (19, 20)))
    assert not check["passed"] and check["unexpected_sample"] == [20] and check["unexpected_count"] == 1
    assert check["targets"][0]["changed"] == 1 and not check["remaining_count"]


def test_unchanged_revision(project):
    w = change(project, reference="A.mkv")
    check = w.verify(ticket(w, (19, 20)))
    assert not check["passed"] and check["remaining_count"] == 1 and not check["unexpected_count"]
    assert check["targets"][0]["changed"] == 0


def test_vfr_misaligned_and_missing_revision(tmp_path):
    p = tmp_path / "project.json"
    for name, offset in [("a", 2), ("b", 3)]:
        generate(tmp_path / f"{name}.mp4", ticks=[0, 1, offset, 5, 7, 8, 10, 13, 16], start=24)
    p.write_text(json.dumps(dict(version=1, video="a.mp4")), encoding="utf8")
    w = Workflow(p)
    assert w.locate(3)["time_q"] == "5/24"
    job = ticket(w, (2, 3))
    with pytest.raises(ValueError, match="reference"):
        w.verify(job)
    w = change(p, reference="b.mp4")
    with pytest.raises(ValueError, match="timing"):
        w.verify(job)
    with pytest.raises(ValueError, match="timing"):
        w.audit(report=True, compare=True)


def test_new_flash_on_unchanged_boundary(tmp_path):
    # A has a single hard cut; B puts a dark frame after the cut, making #1 flash.
    for name, values in [("a", [50, 235, 235]), ("b", [50, 235, 50])]:
        encode(tmp_path / f"{name}.mkv", [Image.new("RGB", (640, 360), (v, v, v)) for v in values])
    p = tmp_path / "project.json"
    write_json(p, dict(version=1, video="a.mkv", reference="b.mkv"))
    w = Workflow(p)
    assert w.audit()["total"] == 0
    check = w.verify(ticket(w, (2, 3)))
    assert not check["passed"] and check["unexpected_count"] == 0
    assert check["remaining_sample"] == [dict(kind="flash", start=1, end=2, location="boundary")]
