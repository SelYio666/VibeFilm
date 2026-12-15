"""Read-only repair contracts and strict validation of a separately rendered revision."""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter

from .audit import binding, shot_at, visible
from .media import digest, video
from .spec import Repair


def plan(w, ticket):
    job = Repair.model_validate(ticket)
    t = w.video
    t.unchanged()
    if job.source != t.sha or job.audit_id != binding(w):
        raise ValueError("Stale repair: source or audit settings/shot map changed")
    if job.targets[-1].end > t.n:
        raise ValueError("Repair outside timeline")
    shots = w.config.shots
    segments = []
    guard = set()
    count = 0
    for span in job.targets:
        a, b = span.start, span.end
        count += b - a
        guard.update((a - 1, b))
        i = bisect_right(shots, a, key=lambda s: s.end)
        while a < b:
            shot = shots[i] if i < len(shots) else None
            if not shot or shot.start > a:
                end = min(b, shot.start) if shot else b
            else:
                end = min(b, shot.end)
                i += 1
            if len(segments) >= 256:
                raise ValueError("More than 256 shot segments; split the repair ticket")
            segments.append(
                dict(start=a, end=end, first=shot_at(shots, a), last=shot_at(shots, end - 1))
            )
            a = end
    neighbors = sorted(
        n for n in guard if 0 <= n < t.n and not any(s.start <= n < s.end for s in job.targets)
    )
    result = dict(
        ticket=job.model_dump(),
        segments=segments,
        allowed_frames=count,
        protected_frames=t.n - count,
        protected_neighbors=neighbors,
        fully_mapped=all(s["first"] for s in segments),
    )
    return dict(result, plan_id=digest(result)[:24])


def revision(w):
    if not w.ref:
        raise ValueError("Set reference to the new revision B")
    if w.reference is None:
        w.reference = w._timeline(w.ref)
    a, b = w.video, w.reference
    a.unchanged()
    b.unchanged()
    if any(a.info[k] != b.info[k] for k in ("width", "height", "ratio", "rotation")):
        raise ValueError("Revision geometry mismatch")
    if (
        a.n != b.n
        or a.duration != b.duration
        or any(x * a.unit != y * b.unit for x, y in zip(a.pts, b.pts))
    ):
        raise ValueError("Revision timing mismatch: check frame count, PTS and duration")
    return b


def differences(a, b):
    with video(a.path) as (ca, sa), video(b.path) as (cb, sb):
        count = 0
        for n, (fa, fb) in enumerate(zip(ca.decode(sa), cb.decode(sb), strict=True)):
            for t, f in ((a, fa), (b, fb)):
                if n >= t.n or f.pts != t.pts[n] or f.time_base != t.unit:
                    raise ValueError("Verification decode did not match index")
            count += 1
            if fa.to_image().tobytes() != fb.to_image().tobytes():
                yield n
        if count != a.n:
            raise ValueError("Incomplete verification decode")
    a.unchanged()
    b.unchanged()


def verify(w, ticket):
    contract = plan(w, ticket)
    a, b = w.video, revision(w)
    spans = contract["ticket"]["targets"]
    ends = [s["end"] for s in spans]
    changed = [0] * len(spans)
    outside = 0
    examples = []
    for n in differences(a, b):
        i = bisect_right(ends, n)
        if i < len(spans) and spans[i]["start"] <= n:
            changed[i] += 1
        else:
            outside += 1
            if len(examples) < 32:
                examples.append(n)
    # A change can create a flash on a protected neighbor without changing its pixels.
    # Keep existing adjacent events out of the result.
    boundaries = set(contract["protected_neighbors"])

    def adjacent(hit):
        return hit.start in boundaries or hit.end - 1 in boundaries

    def identity(hit):
        return hit.kind, hit.start, hit.end

    previous = {identity(h) for h in visible(a, w.config.audit, Counter()) if adjacent(h)}
    remaining = []
    total = 0
    for hit in visible(b, w.config.audit, Counter()):
        i = bisect_right(ends, hit.start)
        overlap = i < len(spans) and spans[i]["start"] < hit.end
        if overlap or (adjacent(hit) and identity(hit) not in previous):
            total += 1
            if len(remaining) < 32:
                remaining.append(
                    dict(
                        kind=hit.kind,
                        start=hit.start,
                        end=hit.end,
                        location="target" if overlap else "boundary",
                    )
                )
    return dict(
        passed=not outside and all(changed) and not total,
        source=a.sha,
        reference=b.sha,
        plan_id=contract["plan_id"],
        checked_frames=a.n,
        protected_frames=contract["protected_frames"],
        comparison="full-resolution RGB24 + presentation times; no audio",
        tail_estimated=a.info["tail_estimated"] or b.info["tail_estimated"],
        targets=[dict(s, changed=n) for s, n in zip(spans, changed)],
        unexpected_count=outside,
        unexpected_sample=examples,
        remaining_count=total,
        remaining_sample=remaining,
    )
