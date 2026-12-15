"""Local plan IDs, resumable checkpoints, editor handoff and guarded revision output."""

import json
from pathlib import Path

import pytest
from flow_demo import fixture
from jsonschema import Draft202012Validator
from make_demo import demo
from PIL import Image
from sound_demo import fixture as sound_fixture
from sound_demo import ticket as sound_ticket

from vibefilm import flow
from vibefilm.media import fingerprint, read_json, write_json
from vibefilm.spec import Flow
from vibefilm.workflow import Workflow


def recipe(*steps):
    return dict(version=1, steps=list(steps))


SCAN = dict(id="scan", op="audit")
FOCUS = dict(id="focus", op="review", selection=dict(frame=19, radius=1))


@pytest.mark.parametrize(
    "steps",
    [
        [],
        [SCAN, SCAN],
        [SCAN | dict(op="shell")],
        [SCAN | dict(command="anything")],
        [SCAN | dict(compare=True)],
        [FOCUS | dict(selection=dict(frame=2, end=8))],
        [dict(id=str(i), op="audit") for i in range(13)],
        [dict(id="../x", op="audit")],
        [SCAN | dict(report="true")],
        [dict(id="x", op="sound", track="sample.wav")],
    ],
)
def test_only_typed_steps(steps):
    with pytest.raises(ValueError):
        Flow.model_validate(recipe(*steps))


def test_patch_and_resume(tmp_path):
    w, job = fixture(tmp_path)
    sha = fingerprint(w.source)
    initial = w.flow(job)
    key = initial["plan_id"]
    assert initial["status"] == "planned" and not (w.workspace / "flows").exists()
    assert initial["cost"]["images"] == 16 and initial["cost"]["audio_bytes"] == 768000
    assert initial["steps"][-1]["requires_local_approval"]
    schema = read_json(Path(__file__).resolve().parents[1] / "schemas/flow.schema.json")
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(job)
    with pytest.raises(ValueError, match="last step"):
        w.flow(recipe(*job["steps"][::-1]))
    first = w.flow(job, key, steps=1)
    assert first["status"] == "paused" and first["next_step"] == "contact" and first["completed"] == 1
    receipt = w.root / first["steps"][0]["artifacts"]["receipt"]
    before = receipt.stat().st_mtime_ns
    waiting = Workflow(w.project).flow(job, key)
    assert (
        waiting["status"] == "awaiting_approval"
        and waiting["completed"] == 3
        and waiting["attempts"] == 3
    )
    assert not list(w.workspace.rglob("*.mkv"))
    assert w.flow(job, key)["status"] == "awaiting_approval"
    final = w.flow(job, key, allow_patch=True, desk=True)
    assert final["attempts"] == 4 and final["status"] == "completed" and final["passed"]
    assert receipt.stat().st_mtime_ns == before
    last = final["steps"][-1]
    facts = last["facts"]
    assert (
        facts["replaced_frames"] == 14
        and facts["protected_frames"] == 106
        and not facts["unexpected_count"]
    )
    dest = w.root / last["artifacts"]["revision.mkv"]
    assert dest.is_file() and dest != w.source
    assert (
        fingerprint(w.source) == sha
        and fingerprint(dest) == read_json(w.root / last["artifacts"]["receipt"])["reference"]
    )
    page = (w.root / final["desk"]).read_text("utf8")
    data = json.loads(page.split('id="payload">', 1)[1].split("</script>", 1)[0])
    assert [x["frame"] for x in data["cards"][-1]] == [19, 38, 73]
    assert all(x["b"] in data["images"] for x in data["cards"][-1])
    assert w.flow(data["recipe"], key, desk=True) == final
    assert len(list(w.workspace.rglob("*.mkv"))) == 1
    dest.write_bytes(b"changed")
    with pytest.raises(ValueError, match="artifacts changed"):
        w.flow(job, key)


def test_rejected_patch_never_published(tmp_path):
    w, job = fixture(tmp_path)
    job = recipe(job["steps"][-1])
    original = fingerprint(w.source)
    Image.new("RGB", (640, 360), "black").save(tmp_path / "patches/00000019.png")
    key = w.flow(job)["plan_id"]
    a = w.flow(job, key, allow_patch=True)
    assert a["status"] == "rejected" and a["passed"] is False and a["next_step"] is None
    assert (
        a["steps"][0]["facts"]["remaining_count"] > 0
        and "revision.mkv" not in a["steps"][0]["artifacts"]
    )
    assert fingerprint(w.source) == original and not list(w.workspace.rglob("*.mkv"))
    assert w.flow(job, key, retry=True, allow_patch=True)["attempts"] == 1


def test_patch_binding_and_input_checks(tmp_path):
    w, job = fixture(tmp_path)
    job = recipe(job["steps"][-1])
    key = w.flow(job)["plan_id"]
    path = tmp_path / "patches/00000019.png"
    Image.new("RGB", (640, 360), "red").save(path)
    with pytest.raises(ValueError, match="Plan changed"):
        w.flow(job, key, allow_patch=True)
    Image.new("RGB", (8, 8)).save(path)
    with pytest.raises(ValueError, match="matching"):
        w.flow(job)
    path.unlink()
    with pytest.raises(ValueError, match="local RGB"):
        w.flow(job)
    for name in ("../outside", ".", ".vibefilm", "C:/invalid"):
        write_json(w.project, read_json(w.project) | dict(frame_patches=name))
        with pytest.raises(ValueError):
            w.flow(job)


def test_reject_audible_input_and_unrepresentable_timing(tmp_path):
    w, job = fixture(tmp_path)
    s = job["steps"][-1]
    ticket = Flow.model_validate(recipe(s)).steps[0].ticket
    from vibefilm.patch import inputs

    w.video.info["audio"] = [dict(rate=48000, channels=2)]
    with pytest.raises(ValueError, match="silent"):
        inputs(w, ticket)
    w.video.info["audio"] = []
    w.video.pts[30] += 1
    with pytest.raises(ValueError, match="timing"):
        inputs(w, ticket)


def test_budget_and_drift(tmp_path):
    w = Workflow(demo(tmp_path))
    job = recipe(SCAN, FOCUS, dict(id="audio", op="sound", track="mix", report=True))
    for override in (dict(max_images=1), dict(max_pixels=100000), dict(max_audio_bytes=0)):
        with pytest.raises(ValueError, match="budget"):
            w.flow(job | override)
    for flags in [
        dict(steps=1),
        dict(steps=True),
        dict(retry=True),
        dict(allow_patch=True),
        dict(steps=13),
    ]:
        with pytest.raises(ValueError):
            w.flow(job, **flags)
    assert not (w.workspace / "flows").exists()
    key = w.flow(job)["plan_id"]
    w.flow(job, key, steps=1)
    with pytest.raises(ValueError, match="changed"):
        w.flow(job | dict(name="different"), key)
    path = tmp_path / "mix.wav"
    path.write_bytes(path.read_bytes()[:-2] + b"\x88\x55")
    with pytest.raises(ValueError, match="changed"):
        w.flow(job, key)
    write_json(w.project, read_json(w.project) | dict(title="new project"))
    assert w.flow(job)["plan_id"] != key


def test_failed_step_and_retry(monkeypatch, tmp_path):
    w = Workflow(demo(tmp_path))
    job = recipe(SCAN, FOCUS)
    key = w.flow(job)["plan_id"]
    run = flow.execute
    calls = []

    def fail_once(w, s, *args):
        calls.append(s.id)
        if len(calls) == 2:
            raise OSError("test output failure")
        return run(w, s, *args)

    monkeypatch.setattr(flow, "execute", fail_once)
    r = w.flow(job, key)
    assert r["status"] == "failed" and r["completed"] == 1 and r["error"]["step"] == "focus"
    with pytest.raises(ValueError, match="retry"):
        w.flow(job, key)
    final = w.flow(job, key, retry=True)
    assert final["status"] == "completed" and final["passed"] is None and final["error"] is None
    assert calls == ["scan", "focus", "focus"] and final["attempts"] == 3


def test_interrupted_step_and_writer_lock(monkeypatch, tmp_path):
    w = Workflow(demo(tmp_path))
    job = recipe(SCAN, FOCUS)
    key = w.flow(job)["plan_id"]

    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(flow, "execute", interrupt)
        with pytest.raises(KeyboardInterrupt):
            w.flow(job, key)
    assert w.flow(job)["status"] == "running"
    with pytest.raises(ValueError, match="retry"):
        w.flow(job, key)
    with flow.exclusive(w.workspace / "flows" / key):
        with pytest.raises(ValueError, match="active writer"):
            w.flow(job, key, retry=True)
    assert w.flow(job, key, retry=True)["completed"] == 2


def test_changed_receipt_and_frames(tmp_path):
    w = Workflow(demo(tmp_path))
    job = recipe(FOCUS, SCAN)
    key = w.flow(job)["plan_id"]
    result = w.flow(job, key, steps=1)
    path = w.root / result["steps"][0]["artifacts"]["manifest.json"]
    pic = next(path.parent.glob("A_*.jpg"))
    pic.write_bytes(b"bad")
    with pytest.raises(ValueError, match="changed"):
        w.flow(job, key)
    write_json(w.root / result["checkpoint"], dict(state={}, checksum="invalid"))
    with pytest.raises(ValueError, match="Damaged"):
        w.flow(job)


def test_verify_stops_on_rejection(tmp_path):
    w = Workflow(demo(tmp_path))
    a = w.audit()
    ticket = dict(
        version=1, source=a["source"], audit_id=a["audit_id"], targets=[dict(start=24, end=25)]
    )
    job = recipe(dict(id="gate", op="verify", ticket=ticket), FOCUS)
    result = w.flow(job, w.flow(job)["plan_id"], desk=True)
    assert (
        result["status"] == "rejected"
        and result["passed"] is False
        and result["steps"][1]["status"] == "pending"
    )
    assert "artifacts" not in result["steps"][1]


def test_sound_verify_and_editor_roundtrip(tmp_path):
    w = Workflow(sound_fixture(tmp_path))
    job = recipe(
        dict(id="listen", op="sound", track="original", against="repaired", report=True),
        dict(
            id="gate",
            op="sound_verify",
            ticket=sound_ticket(w.sound_audit("original")),
            against="repaired",
        ),
    )
    job["name"] = "</script><img src=invalid>"
    a = w.flow(job)
    result = w.flow(job, a["plan_id"], desk=True)
    assert result["passed"] and result["steps"][1]["facts"]["protected_samples"] == 178000
    assert "clips" not in str(result) and "data:image" not in str(result)
    html = (w.root / result["desk"]).read_text("utf8")
    assert job["name"] not in html and "@@DATA@@" not in html
    assert (w.root / result["steps"][0]["artifacts"]["sound.html"]).is_file()


def test_starter_and_cli_exec(tmp_path, monkeypatch, capsys):
    import sys

    from vibefilm.cli import main

    p = demo(tmp_path)

    def call(*args):
        monkeypatch.setattr(sys, "argv", ["vibefilm", "-p", str(p), "flow", *map(str, args)])
        code = main()
        return code, json.loads(capsys.readouterr().out)

    code, reply = call("--desk")
    assert code == 0 and reply["result"]["status"] == "planned"
    page = (tmp_path / reply["result"]["desk"]).read_text("utf8")
    recipe = json.loads(page.split('id="payload">', 1)[1].split("</script>", 1)[0])["recipe"]
    job = tmp_path / "draft.flow.json"
    write_json(job, recipe)
    key = reply["result"]["plan_id"]
    assert call("--execute", key)[0] == 1
    assert call(job, "--execute", "changed")[0] == 1
    code, reply = call(job, "--execute", key, "--steps", "1")
    assert code == 0 and reply["result"]["completed"] == 1 and reply["result"]["passed"] is None


def test_no_patch_on_mcp(tmp_path):
    import asyncio

    pytest.importorskip("mcp")
    from vibefilm.server import make_server

    w, job = fixture(tmp_path)
    job = recipe(job["steps"][-1])
    key = w.flow(job)["plan_id"]

    async def check():
        server = make_server(w.project)
        tools = await server.list_tools()
        spec = next(tool for tool in tools if tool.name == "film_flow_run")
        assert "allow_patch" not in spec.inputSchema["properties"]
        await server.call_tool("film_flow_run", dict(job=job, plan_id=key))

    asyncio.run(check())
    assert w.flow(job)["status"] == "awaiting_approval"
    assert not list(w.workspace.rglob("*.mkv"))
