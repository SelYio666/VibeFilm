"""Frame triage. All observations are candidates; nothing here edits footage."""

from __future__ import annotations

import base64
import json
import math
from bisect import bisect_right
from collections import Counter
from fractions import Fraction
from importlib.resources import files
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import NamedTuple

from . import __version__
from .media import METRICS, digest, folder, write_json
from .spec import clock, seconds


class Hit(NamedTuple):
    priority: int
    start: int
    end: int
    kind: str
    score: float
    recovery: float | None = None


def candidates(t, settings):
    """Stream contiguous black and hold intervals; flash requires a return after one frame."""
    data = base64.b64decode(t.info["metrics"], validate=True)
    if len(data) != t.n * METRICS.size:
        raise ValueError("Bad audit index")

    def row(n):
        return tuple(x / 65535 for x in METRICS.unpack_from(data, n * METRICS.size))

    i = 0
    while i < t.n:
        light, change, _ = row(i)
        if light <= settings.black_max:
            j = i + 1
            while j < t.n and (v := row(j)[0]) <= settings.black_max:
                light = max(light, v)
                j += 1
            yield Hit(3 if not i or j == t.n else 1 if j - i <= 2 else 2, i, j, "black", light)
            i = j
            continue
        if i and i + 1 < t.n and change >= settings.flash_min:
            _, after, recovery = row(i + 1)
            if after >= settings.flash_min and recovery <= settings.return_max:
                yield Hit(1, i, i + 1, "flash", min(change, after), recovery)
        # Keep the first, non-repeated image out of the repair target.
        j = i + 1
        peak = 0
        while j < t.n:
            light, change, _ = row(j)
            if light <= settings.black_max or change > settings.hold_max:
                break
            peak = max(peak, change)
            j += 1
        if j - i >= settings.hold_frames:
            yield Hit(3 if not i or j == t.n else 2, i + 1, j, "hold", peak)
        i = j


def visible(t, settings, stats):
    starts = [r.start for r in settings.ignore]
    for hit in candidates(t, settings):
        k = bisect_right(starts, hit.start) - 1
        if k >= 0 and settings.ignore[k].end >= hit.end:
            stats["ignored"] += 1
        else:
            stats[hit.kind] += 1
            yield hit


def binding(w):
    return digest(
        [
            __version__,
            w.video.sha,
            w.timeline_digest,
            w.config.audit.model_dump(),
            [s.model_dump() for s in w.shots],
        ]
    )[:24]


def shot_at(shots, n):
    idx = bisect_right(shots, n, key=lambda s: s.start) - 1
    if idx < 0 or n >= shots[idx].end:
        return None
    s = shots[idx]
    pos = s.position(n)
    return dict(
        id=s.id,
        local_frame=n - s.start,
        source=s.source,
        source_q=str(pos),
        source_frame=int(pos) if pos.denominator == 1 else None,
        step_q=str(Fraction(s.step_num, s.step_den)),
    )


class Locator:
    def __init__(self, w):
        self.w = w
        self.cues = []
        for c in w.cues.values():
            try:
                frame = c.frame if c.frame is not None else w.video.find(seconds(c.time))
            except ValueError:
                continue
            self.cues.append((frame, c.id))
        self.cues.sort()
        self.chapters = []
        for offset in range(0, len(w.video.info["chapters"]), 100):
            for ch in w.markers("chapters", offset, 100)["items"]:
                if ch["frame"] is not None:
                    self.chapters.append(ch)
        self.chapters.sort(key=lambda c: c["frame"])

    def at(self, n):
        t = self.w.video
        if type(n) is not int or not 0 <= n < t.n:
            raise ValueError("Frame outside timeline")
        k = bisect_right(self.chapters, n, key=lambda c: c["frame"])
        i = bisect_right(self.cues, n, key=lambda c: c[0])
        closest = min(self.cues[max(0, i - 1) : i + 1], key=lambda c: abs(c[0] - n), default=None)
        cue = dict(id=closest[1], frame=closest[0], delta=n - closest[0]) if closest else None
        return dict(
            frame=n,
            time=clock(t.at(n)),
            time_q=str(t.at(n)),
            shot=shot_at(self.w.shots, n),
            chapter=self.chapters[k - 1] if k else None,
            nearest_cue=cue,
        )


def select_page(w, offset, limit, kind):
    t = w.video
    stats = Counter(black=0, hold=0, flash=0, ignored=0)
    # Priority buckets are already in frame order. Retain only the requested page, even at large offsets.
    buckets = {p: [] for p in (1, 2, 3)}
    totals = Counter()
    for hit in visible(t, w.config.audit, stats):
        if kind in ("all", hit.kind):
            totals[hit.priority] += 1
            if offset == 0 and len(buckets[hit.priority]) < limit:
                buckets[hit.priority].append(hit)
    if offset:
        start = {p: offset - sum(totals[q] for q in totals if q < p) for p in buckets}
        seen = Counter()
        for hit in visible(t, w.config.audit, Counter()):
            if kind in ("all", hit.kind):
                p = hit.priority
                if start[p] <= seen[p] < start[p] + limit:
                    buckets[p].append(hit)
                seen[p] += 1
    page = [hit for bucket in buckets.values() for hit in bucket][:limit]
    return page, dict(stats), sum(totals.values())


def audit(w, offset=0, limit=12, kind="all", report=False, compare=False):
    t = w.video
    t.unchanged()
    if (
        kind not in ("all", "black", "hold", "flash")
        or type(offset) is not int
        or not 0 <= offset <= t.n
        or type(limit) is not int
        or not 1 <= limit <= 100
    ):
        raise ValueError("Use all/black/hold/flash, 0 <= offset <= frames, 1 <= limit <= 100")
    if compare and not report:
        raise ValueError("Use --compare with --report")
    if report and limit > 30:
        raise ValueError("At most 30 candidates per HTML page")
    page, counts, total = select_page(w, offset, limit, kind)
    loc = Locator(w)
    items = []
    for hit in page:
        a, b = hit.start, hit.end
        n = (a + b - 1) // 2
        stop = t.at(b) if b < t.n else t.duration
        items.append(
            dict(
                kind=hit.kind,
                priority=hit.priority,
                start=a,
                end=b,
                start_time=clock(t.at(a)),
                end_time=clock(stop),
                duration_q=str(stop - t.at(a)),
                score=round(hit.score, 6),
                recovery=round(hit.recovery, 6) if hit.recovery is not None else None,
                context=[a - 1 if a else None, n, b if b < t.n else None],
                location=loc.at(n),
                selection=dict(frame=n, radius=min(3, (w.config.limits.max_frames - 1) // 2), step=1),
            )
        )
    result = dict(
        version=1,
        engine=__version__,
        title=w.config.title,
        language=w.config.defaults.language,
        source=t.sha,
        audit_id=binding(w),
        frames=t.n,
        duration=clock(t.duration),
        counts=counts,
        total=total,
        offset=offset,
        kind=kind,
        items=items,
        settings=w.config.audit.model_dump(),
    )
    if report:
        if compare:
            from .repair import revision

            result["reference"] = revision(w).sha
        result["artifacts"] = export(w, result)
    return result


def preview_cost(w, result):
    t = w.video
    numbers = sorted({n for hit in result["items"] for n in hit["context"] if n is not None})
    width = min(512, w.config.defaults.width)
    limits = w.config.limits
    count = len(numbers) * (2 if "reference" in result else 1)
    if count > limits.max_frames or count * math.prod(t.dimensions(width)) > limits.max_pixels:
        raise ValueError("Audit preview budget exceeded; reduce --limit or width")
    return numbers, width, count, count * math.prod(t.dimensions(width))


def export(w, result):
    t = w.video
    template = files("vibefilm").joinpath("audit.html").read_text("utf8")
    numbers, width, _, _ = preview_cost(w, result)
    images = {}
    for prefix, timeline in [("", t), ("B", w.reference if "reference" in result else None)]:
        if not numbers or timeline is None:
            continue
        for n, im in timeline.images(numbers, width).items():
            buf = BytesIO()
            im.save(buf, "JPEG", quality=88)
            images[prefix + str(n)] = base64.b64encode(buf.getvalue()).decode("ascii")
    payload = json.dumps(dict(result, images=images), ensure_ascii=True, allow_nan=False).replace(
        "<", r"\u003c"
    )
    target = folder(folder(w.workspace, "audits"), digest([template, result, width])[:24])
    write_json(target / "audit.json", result)
    html = target / "audit.html"
    if html.is_symlink():
        raise ValueError("Refusing linked audit report")
    f = NamedTemporaryFile(dir=target, delete=False)
    temp = Path(f.name)
    try:
        with f:
            f.write(template.replace("@@DATA@@", payload).encode("utf8"))
        temp.replace(html)
    finally:
        temp.unlink(missing_ok=True)
    return {
        name: (target / name).relative_to(w.root).as_posix() for name in ["audit.html", "audit.json"]
    }
