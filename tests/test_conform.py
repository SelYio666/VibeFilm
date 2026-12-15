"""The OTIO reader must never guess a mapping when the picture edit is ambiguous."""

from copy import deepcopy
from fractions import Fraction
from types import SimpleNamespace

import pytest
from sound_demo import edit_list, fixture, ticket

from vibefilm.conform import read_map
from vibefilm.media import read_json, write_json
from vibefilm.spec import Project
from vibefilm.workflow import Workflow


def test_map_and_invalidation(tmp_path):
    project = fixture(tmp_path)
    w = Workflow(project)
    page = w.shot_map(offset=1, limit=1)
    assert page["origin"] == "otio" and page["total"] == 2 and page["unmapped_frames"] == 0
    assert page["timeline_digest"] == w.summary()["timeline_digest"]
    assert page["items"][0]["id"] == "otio-0002"
    assert w.locate(47)["shot"]["source_frame"] == 227
    assert w.locate(48)["shot"]["source_frame"] == 360
    item = w.locate(47)
    job = dict(
        version=1, source=item["source"], audit_id=item["audit_id"], targets=[dict(start=47, end=50)]
    )
    assert len(w.repair_plan(job)["segments"]) == 2
    sound = ticket(w.sound_audit("original"))
    run = w.plan(dict(frame=20))["run_id"]
    edits = edit_list()
    edits["tracks"]["children"][0]["children"][0]["name"] = "new take"
    write_json(tmp_path / "cut.otio", edits)
    changed = Workflow(project)
    assert changed.plan(dict(frame=20))["run_id"] != run
    with pytest.raises(ValueError, match="Stale"):
        changed.repair_plan(job)
    with pytest.raises(ValueError, match="Stale"):
        changed.sound_verify(sound, "repaired")
    for args in [(-1, 1), (0, 101), (False, 1)]:
        with pytest.raises(ValueError):
            w.shot_map(*args)
    with pytest.raises(ValueError, match="manual shots"):
        Project.model_validate(read_json(project) | dict(shots=page["items"]))


def test_gap_and_ignored_references(tmp_path):
    project = fixture(tmp_path)
    doc = edit_list()
    tracks = doc["tracks"]["children"]
    clips = tracks[0]["children"]
    clips[0]["OTIO_SCHEMA"] = "Gap.1"
    clips[1].update(
        OTIO_SCHEMA="Clip.2", media_references={"unused": {"target_url": "file:///not-an-input"}}
    )
    tracks.append(dict(OTIO_SCHEMA="Track.1", kind="Audio", children=[]))
    write_json(tmp_path / "cut.otio", doc)
    w = Workflow(project)
    assert w.shot_map()["unmapped_frames"] == 48 and w.locate(47)["shot"] is None
    assert w.locate(48)["shot"]["id"] == "otio-0002"
    first = w.locate(0)
    plan = w.repair_plan(
        dict(
            version=1,
            source=first["source"],
            audit_id=first["audit_id"],
            targets=[dict(start=47, end=49)],
        )
    )
    assert not plan["fully_mapped"] and plan["segments"][0]["first"] is None


def picture(at=lambda i: Fraction(i, 24)):
    return SimpleNamespace(n=96, unit=Fraction(1, 12288), duration=Fraction(4), at=at)


@pytest.mark.parametrize(
    "bad",
    [
        "transition",
        "trim",
        "nested",
        "effect",
        "disabled",
        "layers",
        "fraction",
        "different_rate",
        "short",
        "zero",
        "nameless",
        "missing",
        "missing_kind",
        "huge",
    ],
)
def test_reject_ambiguous_otio(tmp_path, bad):
    doc = edit_list()
    tracks = doc["tracks"]["children"]
    track = tracks[0]
    clip = track["children"][0]
    r = clip["source_range"]
    if bad == "transition":
        clip["OTIO_SCHEMA"] = "Transition.1"
    elif bad == "trim":
        track["source_range"] = r
    elif bad == "nested":
        clip["OTIO_SCHEMA"] = "Stack.1"
    elif bad == "effect":
        clip["effects"] = [dict(OTIO_SCHEMA="LinearTimeWarp.1")]
    elif bad == "disabled":
        clip["enabled"] = False
    elif bad == "layers":
        tracks.append(deepcopy(track))
    elif bad == "fraction":
        r["start_time"]["value"] = 0.5
    elif bad == "different_rate":
        r["duration"]["rate"] = 25
    elif bad == "short":
        r["duration"]["value"] = 47
    elif bad == "zero":
        r["duration"]["rate"] = 1e-12
    elif bad == "nameless":
        clip["name"] = " "
    elif bad == "missing":
        clip.pop("source_range")
    elif bad == "missing_kind":
        track.pop("kind")
    elif bad == "huge":
        doc["name"] = "x" * 4000000
    write_json(tmp_path / "cut.otio", doc)
    with pytest.raises(ValueError):
        read_map(tmp_path, "cut.otio", picture())


def test_cadence_and_path(tmp_path):
    write_json(tmp_path / "cut.otio", edit_list())
    with pytest.raises(ValueError, match="timing mismatch at frame 5"):
        read_map(tmp_path, "cut.otio", picture(lambda i: Fraction(i, 24) + Fraction(int(i == 5), 120)))
    for path in ["../cut.otio", "cut.json", "no.otio"]:
        with pytest.raises(ValueError):
            read_map(tmp_path, path, picture())
