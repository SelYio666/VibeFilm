"""Command-line adapter. The default transport for agents is UTF-8 JSON."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import av
from pydantic import ValidationError

from . import __version__
from .media import read_json
from .spec import (
    Batch,
    Flow,
    Notes,
    Packet,
    PacketNotes,
    Project,
    RenderManifest,
    RenderRequest,
    Repair,
    Selection,
    SoundTicket,
)
from .workflow import Workflow, parse_config


def cli():
    ap = argparse.ArgumentParser(
        prog="vibefilm", description="Local, frame-accurate review for agents and editors"
    )
    ap.add_argument("-p", "--project", type=Path, default=Path("vibefilm.json"))
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="action", required=True)
    init = sub.add_parser("init", help="create a non-overwriting project next to a video")
    init.add_argument("video", type=Path)
    sub.add_parser("inspect", help="index a video and describe markers, timing and limits")
    sub.add_parser("validate", help="validate project config only")
    sub.add_parser("serve", help="start the optional MCP server over stdio")
    sub.add_parser("doctor", help="report versions of local dependencies")
    sub.add_parser("schema").add_argument(
        "kind",
        choices=[
            "project",
            "selection",
            "notes",
            "batch",
            "repair",
            "soundticket",
            "flow",
            "packet",
            "packetnotes",
            "renderrequest",
            "rendermanifest",
        ],
    )
    sub.add_parser("renderers", help="list registered renderer adapters and their capabilities")
    rplan = sub.add_parser("render-plan", help="read-only shot-level incremental render plan")
    rplan.add_argument("request", type=Path, help="RenderRequest or Repair ticket JSON file")
    rplan.add_argument(
        "--repair-cache",
        action="store_true",
        help="acknowledge and plan quarantine/rebuild of corrupt cache entries",
    )
    rrun = sub.add_parser(
        "render", help="plan or execute local incremental rendering after explicit approval"
    )
    rrun.add_argument("request", type=Path, help="RenderRequest or Repair ticket JSON file")
    rrun.add_argument("--execute", metavar="PLAN_ID", help="run this exact render plan")
    rrun.add_argument(
        "--allow-render",
        action="store_true",
        help="authorize local renderer execution for approved target frames",
    )
    rrun.add_argument("--retry", action="store_true", help="retry an interrupted or failed render")
    rrun.add_argument(
        "--repair-cache",
        action="store_true",
        help="quarantine and rebuild detected corrupt cache entries",
    )
    rmani = sub.add_parser(
        "render-manifest", help="export a standalone external render task manifest JSON"
    )
    rmani.add_argument("request", type=Path, help="RenderRequest or Repair ticket JSON file")
    rmani.add_argument("--repair-cache", action="store_true")
    ring = sub.add_parser(
        "render-ingest", help="validate externally rendered RGB PNGs into an immutable artifact set"
    )
    ring.add_argument("request", type=Path, help="RenderRequest or Repair ticket JSON file")
    ring.add_argument("--source", required=True, help="project-relative directory containing PNG frames")
    ring.add_argument("--execute", required=True, metavar="PLAN_ID", help="matching render plan ID")
    ring.add_argument(
        "--allow-render",
        action="store_true",
        help="authorize validated PNG ingestion into a render artifact set",
    )
    ring.add_argument("--retry", action="store_true")
    ring.add_argument("--repair-cache", action="store_true")
    sub.add_parser("render-status", help="inspect saved render run state and receipt").add_argument(
        "plan_id"
    )
    packet = sub.add_parser("packet", help="plan a local evidence ZIP and listening page")
    packet.add_argument("job", type=Path)
    packet.add_argument("--execute", metavar="PLAN_ID")
    sub.add_parser("packet-notes", help="check feedback against an exported packet").add_argument(
        "notes", type=Path
    )
    flow = sub.add_parser("flow", help="plan or resume a typed local workflow")
    flow.add_argument("job", type=Path, nargs="?", help="omit with --desk to start a new recipe")
    flow.add_argument("--execute", metavar="PLAN_ID", help="run pending steps for this exact plan")
    flow.add_argument("--steps", type=int, help="pause after this many new steps")
    flow.add_argument("--retry", action="store_true", help="re-attempt an interrupted or failed step")
    flow.add_argument(
        "--allow-render",
        action="store_true",
        help="authorize local incremental frame rendering for a render step",
    )
    flow.add_argument(
        "--allow-patch",
        action="store_true",
        help="authorize a separate FFV1 revision for a patch step",
    )
    flow.add_argument(
        "--desk", action="store_true", help="write a local recipe editor with embedded preview frames"
    )
    batch = sub.add_parser("batch", help="plan a named batch; pass --execute PLAN_ID to export")
    batch.add_argument("job", type=Path)
    batch.add_argument("--execute", metavar="PLAN_ID")
    audit = sub.add_parser("audit", help="find visual candidates, optionally build an offline page")
    audit.add_argument("--kind", choices=["all", "black", "hold", "flash"], default="all")
    audit.add_argument("--report", action="store_true")
    audit.add_argument(
        "--compare", action="store_true", help="include time-matched revision B in the report"
    )
    audit.add_argument("--offset", type=int, default=0)
    audit.add_argument("--limit", type=int, default=12)
    sub.add_parser("locate").add_argument("frame", type=int)
    for name in ("repair-plan", "verify"):
        sub.add_parser(name).add_argument("ticket", type=Path)
    m = sub.add_parser("markers")
    m.add_argument("kind", choices=["cuts", "chapters", "cues"])
    m.add_argument("--query", help="Search cue IDs or text, including SRT entries")
    ch = sub.add_parser("chunks")
    ch.add_argument("--size", type=int, default=24)
    ch.add_argument("--overlap", type=int, default=0)
    shots = sub.add_parser("shots", help="list the imported or manual shot map")
    sound = sub.add_parser("sound-audit", help="scan a configured audio track in a frame window")
    sound.add_argument("track")
    sound.add_argument("--against", help="second configured track ID")
    sound.add_argument("--start", type=int, default=0)
    sound.add_argument("--end", type=int, help="exclusive end frame")
    sound.add_argument("--report", action="store_true", help="write an offline player containing PCM")
    check = sub.add_parser("sound-verify", help="compare a revision track against a sound ticket")
    check.add_argument("ticket", type=Path)
    check.add_argument("--against", required=True, help="revision track ID")
    for p in [m, ch, shots]:
        p.add_argument("--offset", type=int, default=0)
        p.add_argument("--limit", type=int, default=30)
    for command in ["plan", "review"]:
        p = sub.add_parser(
            command,
            help="resolve a window"
            + (" and render its artifacts" if command == "review" else " without exporting images"),
        )
        for name in [
            "frame",
            "time",
            "cue",
            "cut",
            "chapter",
            "start",
            "end",
            "profile",
            "radius",
            "step",
        ]:
            p.add_argument("--" + name, type=str if name in ["time", "cue", "profile"] else int)
        p.add_argument("--selection", help="JSON object instead of flags, or - for stdin")
    sub.add_parser("handoff").add_argument("notes", type=Path)
    return ap.parse_args()


def dispatch(a):
    if a.action == "doctor":
        from importlib.metadata import PackageNotFoundError, version

        report = {"vibefilm": __version__, "python": sys.version.split()[0]}
        for name in ["av", "Pillow", "pydantic", "numpy", "mcp"]:
            try:
                report[name] = version(name)
            except PackageNotFoundError:
                report[name] = None
        return report
    if a.action == "schema":
        return {
            "project": Project,
            "selection": Selection,
            "notes": Notes,
            "batch": Batch,
            "repair": Repair,
            "soundticket": SoundTicket,
            "flow": Flow,
            "packet": Packet,
            "packetnotes": PacketNotes,
            "renderrequest": RenderRequest,
            "rendermanifest": RenderManifest,
        }[a.kind].model_json_schema()
    if a.action == "init":
        from .media import local

        f = a.video.resolve(strict=True)
        file = f.with_name("vibefilm.json")
        local(f.parent, f.name)
        options = dict(
            version=1,
            video=f.name,
            title=f.stem[:100],
            defaults={"width": 800, "radius": 4, "language": "zh"},
            profiles={
                "overview": {"radius": 60, "step": 12, "width": 480},
                "detail": {"radius": 1, "width": 1920, "format": "png"},
            },
        )
        Project.model_validate(options)
        with file.open("x", encoding="utf8") as out:
            json.dump(options, out, ensure_ascii=False, indent=2)
        return {"created": str(file)}
    if a.action == "validate":
        return {"valid": True, "title": parse_config(a.project).title}
    if a.action == "serve":
        from .server import serve

        return serve(a.project)
    if a.action in ["plan", "review"]:
        opts = {k: v for k, v in vars(a).items() if k in Selection.model_fields and v is not None}
        if a.selection is not None:
            if opts:
                raise ValueError("Use either flags or --selection, not both")
            opts = json.loads(sys.stdin.buffer.read(65536) if a.selection == "-" else a.selection)
        selection = Selection.model_validate(opts)
        return getattr(Workflow(a.project), a.action)(selection)
    w = Workflow(a.project)
    if a.action == "flow":
        if a.job is None:
            if not a.desk or a.execute is not None:
                raise ValueError("Start with flow --desk, or supply a flow JSON file")
            job = dict(version=1, name=w.config.title[:80], steps=[dict(id="scan", op="audit")])
        else:
            job = read_json(a.job)
        return w.flow(
            job,
            a.execute,
            steps=a.steps,
            retry=a.retry,
            allow_patch=a.allow_patch,
            allow_render=a.allow_render,
            desk=a.desk,
        )
    if a.action == "renderers":
        return {"adapters": w.renderers()}
    if a.action == "render-plan":
        return w.render_plan(read_json(a.request), repair_cache=True if a.repair_cache else None)
    if a.action == "render":
        return w.render_run(
            read_json(a.request),
            a.execute,
            allow_render=a.allow_render,
            retry=a.retry,
            repair_cache=True if a.repair_cache else None,
        )
    if a.action == "render-manifest":
        return w.render_manifest(read_json(a.request), repair_cache=True if a.repair_cache else None)
    if a.action == "render-ingest":
        return w.render_ingest(
            read_json(a.request),
            a.execute,
            a.source,
            allow_render=a.allow_render,
            retry=a.retry,
            repair_cache=True if a.repair_cache else None,
        )
    if a.action == "render-status":
        return w.render_status(a.plan_id)
    if a.action == "packet":
        return w.packet(read_json(a.job), a.execute)
    if a.action == "packet-notes":
        return w.packet_notes(read_json(a.notes))
    if a.action == "batch":
        return w.batch(read_json(a.job), a.execute)
    if a.action == "inspect":
        return w.summary()
    if a.action == "audit":
        return w.audit(a.offset, a.limit, a.kind, a.report, a.compare)
    if a.action == "shots":
        return w.shot_map(a.offset, a.limit)
    if a.action == "sound-audit":
        return w.sound_audit(a.track, a.start, a.end, a.against, a.report)
    if a.action == "sound-verify":
        return w.sound_verify(read_json(a.ticket), a.against)
    if a.action == "locate":
        return w.locate(a.frame)
    if a.action in ("repair-plan", "verify"):
        ticket = read_json(a.ticket)
        return w.verify(ticket) if a.action == "verify" else w.repair_plan(ticket)
    if a.action == "markers":
        return w.markers(a.kind, a.offset, a.limit, a.query)
    if a.action == "chunks":
        return w.chunks(a.size, a.overlap, a.offset, a.limit)
    if a.action == "handoff":
        return w.handoff(read_json(a.notes))
    raise ValueError("Unknown command")


def main():
    a = cli()
    try:
        result = dispatch(a)
        if a.action == "serve":
            return 0
        response = {"ok": True, "result": result}
    except (ValueError, OSError, ImportError, av.error.FFmpegError, ValidationError) as e:
        response = {"ok": False, "error": {"type": type(e).__name__, "message": str(e)[:1500]}}
    sink = sys.stderr if a.action == "serve" else sys.stdout
    sink.buffer.write((json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n").encode("utf8"))
    return 0 if response["ok"] else 1
