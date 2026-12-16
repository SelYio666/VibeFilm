import asyncio
import os
import sys
from pathlib import Path

import pytest
from make_demo import demo

from vibefilm.media import read_json, write_json


def test_stdio(tmp_path):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    p = demo(tmp_path)

    async def exercise():
        env = os.environ | {
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "PYTHONUTF8": "1",
        }
        proc = StdioServerParameters(
            command=sys.executable, args=["-m", "vibefilm", "-p", str(p), "serve"], env=env
        )
        async with stdio_client(proc) as (reader, writer), ClientSession(reader, writer) as client:
            await client.initialize()
            tools = await client.list_tools()
            assert len(tools.tools) == 23
            tool_map = {t.name: t for t in tools.tools}
            assert "allow_patch" not in tool_map["film_flow_run"].inputSchema["properties"]
            assert "allow_render" not in tool_map["film_flow_run"].inputSchema["properties"]

            async def call(name, **data):
                result = await client.call_tool("film_" + name, data)
                assert not result.isError, result
                return result.structuredContent

            meta = await call("inspect")
            assert meta["frames"] == 96
            adapters = (await call("renderers"))["adapters"]
            assert any(a["id"] == "pillow-slate" and a["status"] == "implemented" for a in adapters)
            assert any(a["id"] == "blender" and a["status"] == "interface_reserved" for a in adapters)
            assert (await call("render_status", plan_id="0" * 24))["status"] == "not_found"
            req = dict(
                version=1,
                selection=dict(frame=24, profile="studio"),
                tracks=["hit"],
                question="Check timing",
            )
            key = (await call("packet_plan", request=req))["plan_id"]
            exported = await call("packet_export", request=req, plan_id=key)
            assert "evidence.zip" in exported["artifacts"] and "media" not in exported
            reply = dict(version=1, packet_id=key, notes=[dict(frame=24, track="T1", text="Verify")])
            assert (await call("packet_notes", notes=reply))["items"][0]["track"] == "hit"
            job = dict(
                version=1,
                steps=[
                    dict(id="scan", op="audit"),
                    dict(id="check", op="review", selection=dict(frame=20)),
                ],
            )
            planned = await call("flow_plan", job=job)
            assert planned["status"] == "planned"
            first = await call("flow_run", job=job, plan_id=planned["plan_id"])
            assert first["status"] == "paused" and first["completed"] == 1
            finished = await call("flow_run", job=job, plan_id=planned["plan_id"])
            assert finished["status"] == "completed" and finished["completed"] == 2
            assert (await call("flow_plan", job=job))["status"] == "completed"
            assert (await client.call_tool("film_flow_run", dict(job=job, plan_id="wrong"))).isError
            assert (await call("shots"))["unmapped_frames"] == 96
            sound = await call("sound_audit", track="hit", against="late", report=True)
            assert sound["delay"]["b_later_ms"] == 125 and "clips" not in sound
            assert "sound.html" in sound["artifacts"]
            task = {k: sound[k] for k in ("version", "source", "track", "sound_id", "window")}
            task["targets"] = [dict(start=24, end=25)]
            assert not (await call("sound_verify", ticket=task, against="mix"))["passed"]
            audit = await call("audit", report=True)
            assert "images" not in audit and "audit.html" in audit["artifacts"]
            assert (await call("locate", frame=24))["shot"] is None
            ticket = {k: audit[k] for k in ("version", "source", "audit_id")}
            ticket["targets"] = [dict(start=24, end=25)]
            contract = await call("repair_plan", ticket=ticket)
            assert contract["protected_frames"] == 95
            check = await call("verify", ticket=ticket)
            assert not check["passed"] and check["unexpected_count"] > 0
            assert (await call("chunks", size=24))["total"] == 4
            assert (await call("markers", kind="cues", query="ring"))["total"] == 1
            args = {"selection": {"frame": 24, "profile": "pair"}}
            plan = await call("plan", **args)
            review = await call("review", **args)
            assert plan["focus"] == 24 and plan["run_id"] == review["run_id"]
            packet = {
                "version": 1,
                "source": meta["source"],
                "run_id": review["run_id"],
                "notes": [{"frame": 23, "text": "hold"}],
            }
            assert (await call("handoff", notes=packet))["items"][0]["frame"] == 23
            assert (await client.call_tool("film_plan", {"selection": {"frame": -1}})).isError
            audio = await call("review", selection={"frame": 24, "profile": "studio", "radius": 3})
            assert audio["tracks"][1]["id"] == "hit" and "clips" not in audio
            packet["run_id"] = audio["run_id"]
            packet["notes"] = [
                {"frame": 24, "track": "hit", "region": {"x0": 0.25, "y0": 0.25, "x1": 0.75, "y1": 0.75}}
            ]
            item = (await call("handoff", notes=packet))["items"][0]
            assert item["evidence"]["changed_pixels"] > 0 and item["track"] == "hit"
            preview = await client.call_tool("film_preview", {"frame": 24})
            assert preview.content[0].type == "image" and preview.content[0].mimeType == "image/jpeg"
            write_json(p, read_json(p) | {"allow_preview": False})
            assert (await client.call_tool("film_preview", {"frame": 24})).isError

    asyncio.run(asyncio.wait_for(exercise(), 60))
