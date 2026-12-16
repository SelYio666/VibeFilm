"""A small inspect → locate → plan → review → handoff workflow."""

from __future__ import annotations

import base64
import csv
import json
import math
import re
import shutil
import tempfile
from fractions import Fraction
from importlib.resources import files
from pathlib import Path

import av
import PIL
from PIL import Image, ImageDraw

from . import __version__, audit, conform, render, repair, sound
from .audio import audio_plan, render_tracks
from .difference import evidence
from .media import Timeline, digest, fingerprint, folder, local, read_json, write_json
from .renderers import RendererRegistry, default_registry
from .spec import Batch, Notes, Project, Selection, clock, seconds
from .subtitles import read_srt


def parse_config(path):
    return Project.model_validate(read_json(Path(path)))


def contact(pairs, dest, columns):
    cols = min(len(pairs), columns)
    count = math.ceil(len(pairs) / cols)
    w = 288
    h = 162 if not pairs[0][1] else 324
    image = Image.new("RGB", (cols * (w + 8) + 8, count * (h + 36) + 8), "#121721")
    draw = ImageDraw.Draw(image)
    for k, (row, ref) in enumerate(pairs):
        x = 8 + k % cols * (w + 8)
        y = 8 + k // cols * (h + 36)
        for j, r in enumerate((row, ref)):
            if not r:
                continue
            with Image.open(dest / r["file"]) as i:
                i.thumbnail((w, 162))
                image.paste(i, (x + (w - i.width) // 2, y + 162 * j + (162 - i.height) // 2))
        tag = f"A #{row['frame']}   {row['time']}" + (f"   B #{ref['frame']}" if ref else "")
        draw.text((x + 2, y + h + 6), tag, fill="#e5ebf2")
    image.save(dest / "sheet.jpg", quality=88)


def template():
    base = files("vibefilm")
    return (
        base.joinpath("viewer.html")
        .read_text("utf8")
        .replace("/*@@DESK@@*/", base.joinpath("desk.js").read_text("utf8"))
    )


def viewer(data, dest):
    """Self-contained HTML. Metadata is data, never interpolated markup."""
    images = {}
    for row in data["frames"]:
        for r in [row, row.get("reference")]:
            if r and r["file"] not in images:
                mime = "png" if r["file"].endswith("png") else "jpeg"
                content = base64.b64encode((dest / r["file"]).read_bytes()).decode("ascii")
                images[r["file"]] = f"data:image/{mime};base64,{content}"
    clips = {
        t["file"]: base64.b64encode((dest / t["file"]).read_bytes()).decode("ascii")
        for t in data["tracks"]
    }
    payload = json.dumps(
        dict(data, images=images, clips=clips), ensure_ascii=True, allow_nan=False, separators=(",", ":")
    ).replace("<", r"\u003c")
    (dest / "review.html").write_text(template().replace("@@DATA@@", payload), encoding="utf8")


class Workflow:
    """Bind one trusted project file. No agent-supplied input paths or shell commands."""

    def __init__(self, project, *, renderers: RendererRegistry | None = None):
        if renderers is not None and not isinstance(renderers, RendererRegistry):
            raise ValueError("renderers must be a RendererRegistry instance")
        self._renderers = renderers if renderers is not None else default_registry()
        self.project = Path(project).resolve(strict=True)
        self.root = self.project.parent
        self.config = parse_config(self.project)
        self.source = local(self.root, self.config.video)
        self.ref = local(self.root, self.config.reference) if self.config.reference else None
        self.cues = {c.id: c for c in self.config.cues}
        self.subtitle_digest = None
        if self.config.subtitles:
            lines = read_srt(local(self.root, self.config.subtitles, srt=True))
            self.subtitle_digest = digest([c.model_dump() for c in lines])
            for cue in lines:
                if cue.id in self.cues:
                    raise ValueError("SRT marker overlaps a configured cue ID")
                self.cues[cue.id] = cue
        self.workspace = folder(self.root, ".vibefilm")
        self.cache = folder(self.workspace, "index")
        self.runs = folder(self.workspace, "reviews")
        self.video = self._timeline(self.source)
        self.reference = None
        for c in self.config.cues:
            self._cue_frame(c)
        self.shots, self.timeline_digest = (
            conform.read_map(self.root, self.config.timeline, self.video)
            if self.config.timeline
            else (self.config.shots, None)
        )
        for spans in [self.shots, self.config.audit.ignore]:
            if spans and spans[-1].end > self.video.n:
                raise ValueError("Shot or ignored range outside timeline")

    def shot_map(self, offset=0, limit=30):
        return conform.page(self, offset, limit)

    def sound_audit(self, track, start=0, end=None, against=None, report=False):
        return sound.audit(self, track, start, end, against, report)

    def sound_verify(self, ticket, against):
        return sound.verify(self, ticket, against)

    def locate(self, frame):
        self.video.unchanged()
        return dict(source=self.video.sha, audit_id=audit.binding(self), **audit.Locator(self).at(frame))

    def audit(self, offset=0, limit=12, kind="all", report=False, compare=False):
        return audit.audit(self, offset, limit, kind, report, compare)

    def repair_plan(self, ticket):
        return repair.plan(self, ticket)

    def renderers(self):
        return self._renderers.list()

    def render_plan(self, request, *, repair_cache=None):
        """Read-only shot-level and frame-level render plan with cache status and blockers."""
        fresh = Workflow(self.project, renderers=self._renderers)
        return render.plan(fresh, request, repair_cache=repair_cache)

    def render_manifest(self, request, *, repair_cache=None):
        """Non-executing handoff: export a standalone render task manifest JSON."""
        fresh = Workflow(self.project, renderers=self._renderers)
        return render.export_manifest(fresh, request, repair_cache=repair_cache)

    def render_run(
        self,
        request,
        expected_plan=None,
        *,
        allow_render=False,
        retry=False,
        repair_cache=None,
    ):
        """Execute local incremental rendering after explicit local authorization."""
        fresh = Workflow(self.project, renderers=self._renderers)
        return render.execute(
            fresh,
            request,
            expected_plan,
            allow_render=allow_render,
            retry=retry,
            repair_cache=repair_cache,
        )

    def render_ingest(
        self,
        request,
        expected_plan,
        source_dir,
        *,
        allow_render=False,
        retry=False,
        repair_cache=None,
    ):
        """Strictly validate externally rendered PNGs and publish an immutable artifact set."""
        fresh = Workflow(self.project, renderers=self._renderers)
        return render.ingest(
            fresh,
            request,
            expected_plan,
            source_dir,
            allow_render=allow_render,
            retry=retry,
            repair_cache=repair_cache,
        )

    def render_status(self, plan_id):
        """Inspect saved render execution state and receipt for cross-session recovery."""
        fresh = Workflow(self.project, renderers=self._renderers)
        return render.status(fresh, plan_id)

    def verify(self, ticket):
        return repair.verify(self, ticket)

    def _timeline(self, path):
        return Timeline(path, self.cache, self.config.scan, self.config.limits.max_index_frames)

    def _cue_frame(self, c):
        n = c.frame if c.frame is not None else self.video.find(seconds(c.time))
        if n >= self.video.n:
            raise ValueError(f"Cue {c.id} beyond video end")
        return n

    def summary(self):
        t = self.video
        m = t.info
        delta = {b - a for a, b in zip(t.pts, t.pts[1:])}
        return dict(
            version=1,
            title=self.config.title,
            source=t.sha,
            frames=t.n,
            first_pts=t.pts[0],
            duration=clock(t.duration),
            duration_q=str(t.duration),
            time_base=str(t.unit),
            uniform_ticks=len(delta) == 1,
            tail_estimated=m["tail_estimated"],
            audio=m["audio"],
            width=m["width"],
            height=m["height"],
            codec=m["codec"],
            rotation=m["rotation"],
            chapters=len(m["chapters"]),
            cues=len(self.cues),
            shots=len(self.shots),
            timeline_digest=self.timeline_digest,
            cuts=len(m["cuts"]),
            has_reference=bool(self.ref),
            sample_rate=self.config.defaults.sample_rate,
            limits=self.config.limits.model_dump(),
            profiles=list(self.config.profiles),
            allow_preview=self.config.allow_preview,
            has_render_config=bool(self.config.render),
            render_adapters=[a["id"] for a in self._renderers.list()],
            track_ids=[x.id for x in self.config.tracks],
            cached=t.cached,
        )

    def markers(self, kind="cues", offset=0, limit=30, query=None):
        if not (kind in ("cues", "cuts", "chapters") and 0 <= offset and 1 <= limit <= 100):
            raise ValueError("Use cues/cuts/chapters, offset>=0, 1<=limit<=100")
        t = self.video
        items = list(self.cues.values()) if kind == "cues" else t.info[kind]
        if query is not None:
            if kind != "cues" or not query.strip() or len(query) > 120:
                raise ValueError("Query requires 1..120 characters and kind=cues")
            items = [
                c
                for c in items
                if query.casefold() in c.title.casefold() or query.casefold() in c.id.casefold()
            ]
        rows = []
        for index, item in enumerate(items[offset : offset + limit], offset):
            if kind == "cues":
                extra = {"id": item.id, "title": item.title, "requested_time": item.time}
                try:
                    n = self._cue_frame(item)
                except ValueError:
                    rows.append(dict(index=index, frame=None, **extra))
                    continue
            elif kind == "cuts":
                n = item["frame"]
                extra = {"score": item["score"]}
            else:
                at = Fraction(item["at"])
                extra = {"title": item["title"], "chapter_q": str(at)}
                if at >= t.duration:
                    rows.append(dict(index=index, frame=None, **extra))
                    continue
                n = t.find(max(at, Fraction(0)))
                # Resolve millisecond chapter rounding only for presentation markers.
                if n + 1 < t.n and t.at(n + 1) - at <= Fraction(1, 2000):
                    n += 1
            rows.append(dict(index=index, frame=n, time=clock(t.at(n)), **extra))
        return dict(kind=kind, total=len(items), offset=offset, items=rows)

    def _request(self, selection, *, pictures_only=False):
        q = selection if isinstance(selection, Selection) else Selection.model_validate(selection)
        overrides = {k: getattr(q, k) for k in ("step", "radius") if getattr(q, k) is not None}
        if pictures_only:
            overrides.update(compare="off", offset_ms=0, listen=False, sheet=False, viewer=False)
        s = self.config.settings(q.profile, overrides)
        v = self.video
        v.unchanged()
        if q.start is not None:
            if q.end > v.n:
                raise ValueError("Range past end; use exclusive end <= frame count")
            focus = q.start
            ns = range(q.start, q.end, s.step)
            clipped = False
        else:
            if q.frame is not None:
                focus = q.frame
            elif q.time is not None:
                focus = v.find(seconds(q.time))
            elif q.cue is not None:
                if q.cue not in self.cues:
                    raise ValueError("Unknown cue")
                focus = self._cue_frame(self.cues[q.cue])
            else:
                kind, num = ("cuts", q.cut) if q.cut is not None else ("chapters", q.chapter)
                items = self.markers(kind, num, 1)["items"]
                if not items or items[0]["frame"] is None:
                    raise ValueError("Marker is not in the video")
                focus = items[0]["frame"]
            if not 0 <= focus < v.n:
                raise ValueError(f"Frame outside 0..{v.n - 1}")
            r = (s.radius // s.step) * s.step
            clipped = focus - r < 0 or focus + r >= v.n
            ns = [i for i in range(focus - r, focus + r + 1, s.step) if 0 <= i < v.n]
        limits = self.config.limits
        if len(ns) > limits.max_frames:
            raise ValueError(
                f"Frame budget exceeded ({len(ns)}>{limits.max_frames}); narrow, increase step or split ranges"
            )
        ns = list(ns)
        px = math.prod(v.dimensions(s.width)) * len(ns)
        ref = None
        rn = []
        if s.compare != "off":
            if not self.ref:
                raise ValueError("Missing reference")
            if not self.reference:
                self.reference = self._timeline(self.ref)
            ref = self.reference
            ref.unchanged()
            rn = (
                ns[:]
                if s.compare == "frame"
                else [ref.find(v.at(n) + Fraction(s.offset_ms, 1000)) for n in ns]
            )
            if max(rn) >= ref.n:
                raise ValueError("Reference too short")
            px += math.prod(ref.dimensions(s.width)) * len(set(rn))
        if px > limits.max_pixels:
            raise ValueError(f"Pixel budget exceeded ({px}>{limits.max_pixels}); reduce width or count")
        rows = []
        for i, n in enumerate(ns):
            row = v.row(n, s.sample_rate)
            row["file"] = f"A_{n:08d}.{s.format}"
            if ref:
                row["reference"] = ref.row(rn[i], s.sample_rate) | {"file": f"B_{rn[i]:08d}.{s.format}"}
            rows.append(row)
        record = dict(
            version=1,
            engine=__version__,
            libraries={"av": av.__version__, "pillow": PIL.__version__},
            tracks=audio_plan(self.root, v, self.config, rows) if s.listen else [],
            comparable=bool(
                ref
                and v.dimensions(s.width) == ref.dimensions(s.width)
                and v.info["ratio"] == ref.info["ratio"]
            ),
            viewer_digest=digest(template()) if s.viewer else None,
            title=self.config.title,
            source=v.sha,
            reference=ref.sha if ref else None,
            focus=focus,
            clipped=clipped,
            selection=q.model_dump(exclude_none=True),
            options=s.model_dump(),
            frames=rows,
            pixels=px,
            frame_count=v.n,
            config_digest=digest(
                [self.config.model_dump(exclude_unset=True), self.subtitle_digest, self.timeline_digest]
            ),
        )
        record["run_id"] = digest(record)[:24]
        return record, s, ns, rn

    def plan(self, selection):
        record, s, ns, rn = self._request(selection)
        return {
            k: record[k]
            for k in ("source", "run_id", "selection", "focus", "options", "clipped", "pixels")
        } | dict(
            count=len(ns),
            first=ns[0],
            last=ns[-1],
            reference_images=len(set(rn)),
            audio_bytes=sum(t["samples"] * t["channels"] * 2 for t in record["tracks"]),
            tracks=[t["id"] for t in record["tracks"]],
            comparable=record["comparable"],
            point=record["frames"][ns.index(record["focus"])],
        )

    def flow(
        self,
        job,
        expected_plan=None,
        *,
        steps=None,
        retry=False,
        allow_patch=False,
        allow_render=False,
        desk=False,
    ):
        """Plan or resume the current on-disk project. A plan ID is not permission to edit."""
        from .flow import run

        return run(
            Workflow(self.project, renderers=self._renderers),
            job,
            expected_plan,
            steps=steps,
            retry=retry,
            allow_patch=allow_patch,
            allow_render=allow_render,
            desk=desk,
        )

    def packet(self, request, expected_plan=None):
        """Plan an explicit local evidence packet, or write it with the reviewed plan ID."""
        from .packet import run

        return run(Workflow(self.project), request, expected_plan)

    def packet_notes(self, notes):
        from .packet import handoff

        return handoff(Workflow(self.project), notes)

    def batch(self, job, expected_plan=None):
        """Plan every task before export. A matching plan ID guards against drift, not access."""
        spec = Batch.model_validate(job)
        plans = {label: self.plan(selection) for label, selection in spec.jobs.items()}
        images = sum(p["count"] + p["reference_images"] for p in plans.values())
        pixels = sum(p["pixels"] for p in plans.values())
        if images > spec.max_images or pixels > spec.max_pixels:
            raise ValueError(f"Batch budget exceeded ({images} images, {pixels} pixels)")
        key = digest([spec.model_dump(), [(label, p["run_id"]) for label, p in plans.items()]])[:24]
        result = dict(
            plan_id=key,
            images=images,
            pixels=pixels,
            audio_bytes=sum(p["audio_bytes"] for p in plans.values()),
            plans=plans,
            executed=False,
        )
        if expected_plan is None:
            return result
        if key != expected_plan:
            raise ValueError("Plan changed; inspect the new plan before running")
        result["reviews"] = {label: self.review(selection) for label, selection in spec.jobs.items()}
        result["executed"] = True
        return result

    def _load(self, run_id):
        if not re.fullmatch("[0-9a-f]{24}", run_id):
            raise ValueError("Invalid run ID")
        path = self.runs / run_id
        if path.resolve() != path:
            raise ValueError("Invalid review location")
        file = path / "manifest.json"
        if not file.is_file() or file.is_symlink():
            raise ValueError("Incomplete or unknown review")
        data = read_json(file)
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("selection"), dict)
            or not isinstance(data.get("hashes"), dict)
        ):
            raise ValueError("Damaged review manifest")
        record, *_ = self._request(data["selection"])
        if record["run_id"] != run_id or any(data.get(k) != v for k, v in record.items()):
            raise ValueError("Project or selection changed; generate a new review")
        return path, data

    def review(self, selection):
        record, s, ns, rn = self._request(selection)
        key = record["run_id"]
        dest = self.runs / key
        cached = dest.exists()
        names = (
            ["manifest.json", "frames.csv"]
            + [t["file"] for t in record["tracks"]]
            + (["sheet.jpg"] if s.sheet else [])
            + (["review.html"] if s.viewer else [])
        )
        if cached:
            _, data = self._load(key)
            expected = set(names[1:]) | {
                r["file"] for row in record["frames"] for r in [row, row.get("reference")] if r
            }
            if set(data["hashes"]) != expected or any(
                (dest / n).is_symlink()
                or not (dest / n).is_file()
                or fingerprint(dest / n) != data["hashes"][n]
                for n in expected
            ):
                raise ValueError("Review artifacts changed; move the damaged review aside first")
        else:
            tmp = Path(tempfile.mkdtemp(dir=self.runs, prefix=".pending-"))
            try:
                for label, track, targets in [("A", self.video, ns), ("B", self.reference, rn)]:
                    if not targets:
                        continue
                    images = track.images(targets, s.width)
                    for n, im in images.items():
                        im.save(
                            tmp / f"{label}_{n:08d}.{s.format}",
                            **({"quality": s.quality} if s.format == "jpg" else {}),
                        )
                    del images
                pairs = [(row, row.get("reference")) for row in record["frames"]]
                fields = [
                    "frame",
                    "time",
                    "time_q",
                    "pts",
                    "time_base",
                    "end_q",
                    "sample",
                    "keyframe",
                    "file",
                ]
                with (tmp / "frames.csv").open("w", encoding="utf-8", newline="") as f:
                    writer = csv.writer(f)
                    writer.writerow(fields + ["ref_" + k for k in fields])
                    for a, b in pairs:
                        writer.writerow([r.get(k, "") for r in (a, b or {}) for k in fields])
                if record["tracks"]:
                    render_tracks(self.root, self.video, self.config, record["tracks"], tmp)
                if s.sheet:
                    contact(pairs, tmp, s.columns)
                if s.viewer:
                    viewer(record, tmp)
                record["hashes"] = {f.name: fingerprint(f) for f in tmp.iterdir()}
                write_json(tmp / "manifest.json", record)
                self.video.unchanged()
                if rn:
                    self.reference.unchanged()
                tmp.rename(dest)
            finally:
                if tmp.exists():
                    shutil.rmtree(tmp)
        return dict(
            run_id=key,
            cached=cached,
            count=len(ns),
            focus=record["focus"],
            clipped=record["clipped"],
            artifacts={n: (dest / n).relative_to(self.root).as_posix() for n in names},
            point=record["frames"][ns.index(record["focus"])],
            tracks=[{k: t[k] for k in ("id", "file", "samples", "rate")} for t in record["tracks"]],
            comparable=record["comparable"],
        )

    def handoff(self, notes):
        obj = Notes.model_validate(notes)
        if obj.source != self.video.sha:
            raise ValueError("Source mismatch")
        folder, data = self._load(obj.run_id)
        for track in data["tracks"]:
            path = folder / track["file"]
            if (
                path.is_symlink()
                or not path.is_file()
                or fingerprint(path) != data["hashes"].get(track["file"])
            ):
                raise ValueError("Review audio changed; repeat review")
        by_id = {r["frame"]: r for r in data["frames"]}
        items = []
        seen = set()
        for note in obj.notes:
            if note.frame not in by_id or note.frame in seen:
                raise ValueError("Duplicate note or frame outside review")
            seen.add(note.frame)
            row = by_id[note.frame]
            if note.track is not None and note.track not in {t["id"] for t in data["tracks"]}:
                raise ValueError("Track outside review")
            items.append(
                dict(
                    frame=note.frame,
                    time=row["time"],
                    sample=row["sample"],
                    text=note.text,
                    region=note.region.model_dump() if note.region else None,
                    track=note.track,
                    evidence=evidence(folder, data, row, note.region),
                    # Audio windows can include silence before an anchored stem. Keep
                    # their original bounds rather than silently losing that track.
                    selection=data["selection"]
                    if data["tracks"]
                    else {
                        "frame": note.frame,
                        **(
                            {
                                k: data["selection"][k]
                                for k in ("profile", "radius", "step")
                                if k in data["selection"]
                            }
                        ),
                    },
                )
            )
        return dict(
            source=obj.source, run_id=obj.run_id, sample_rate=data["options"]["sample_rate"], items=items
        )

    def chunks(self, size=24, overlap=0, offset=0, limit=30):
        if not (
            1 <= size <= self.config.limits.max_frames
            and 0 <= overlap < size
            and offset >= 0
            and 1 <= limit <= 100
        ):
            raise ValueError(
                "Require 0 <= overlap < size <= max_frames and 1 <= limit <= 100, offset >= 0"
            )
        step = size - overlap
        total = 1 + max(0, math.ceil((self.video.n - size) / step))
        pieces = []
        for j in range(offset, min(total, offset + limit)):
            start = j * step
            end = min(start + size, self.video.n)
            pieces.append(
                dict(
                    index=j,
                    time=clock(self.video.at(start)),
                    selection={"start": start, "end": end, "step": 1},
                )
            )
        return dict(total=total, offset=offset, items=pieces)
