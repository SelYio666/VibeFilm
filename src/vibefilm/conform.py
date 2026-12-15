"""Conservative OTIO JSON reader: one flat, unretimed picture track. Never opens referenced media."""

from __future__ import annotations

from fractions import Fraction

from .media import digest, local, read_json
from .spec import Shot


def node(value, *kinds):
    if not isinstance(value, dict) or value.get("OTIO_SCHEMA") not in kinds:
        raise ValueError("Unsupported OTIO node; expected " + " / ".join(kinds))
    if value.get("effects", []) != [] or value.get("enabled", True) is not True:
        raise ValueError("Flatten OTIO effects and disabled items before importing")
    return value


def children(group, kind):
    obj = node(group, kind)
    if obj.get("source_range") is not None or not isinstance(obj.get("children"), list):
        raise ValueError("OTIO stack/track trims and missing children are unsupported")
    return obj["children"]


def rational(value):
    obj = node(value, "RationalTime.1")
    n, r = obj.get("value"), obj.get("rate")
    if type(n) not in (int, float) or not 0 <= n <= 99999999 or int(n) != n:
        raise ValueError("OTIO requires nonnegative integral frames")
    if type(r) not in (int, float) or not 0.1 <= r <= 1000:
        raise ValueError("Invalid OTIO rate")
    return int(n), Fraction(str(r)).limit_denominator(100000)


def read_map(root, relative, timeline):
    path = local(root, relative, otio=True)
    try:
        obj = node(read_json(path), "Timeline.1")
        key = digest(obj)
    except RecursionError as e:
        raise ValueError("OTIO document is too deeply nested") from e
    tracks = children(obj.get("tracks"), "Stack.1")
    if not all(
        isinstance(x, dict) and x.get("OTIO_SCHEMA") == "Track.1" and x.get("kind") in ("Video", "Audio")
        for x in tracks
    ):
        raise ValueError("Expected explicit Video/Audio OTIO tracks")
    picture = [x for x in tracks if x["kind"] == "Video"]
    if len(picture) != 1:
        raise ValueError("Exactly one OTIO video track is required")
    items = children(picture[0], "Track.1")
    if not 1 <= len(items) <= 10000:
        raise ValueError("Use 1..10000 OTIO clips and gaps")
    cursor = 0
    rate = None
    shots = []
    for idx, raw in enumerate(items):
        item = node(raw, "Clip.1", "Clip.2", "Gap.1")
        span = node(item.get("source_range"), "TimeRange.1")
        start, r = rational(span.get("start_time"))
        length, dr = rational(span.get("duration"))
        rate = rate or r
        if not length or r != rate or dr != rate:
            raise ValueError("OTIO requires positive durations and a single rate")
        if item["OTIO_SCHEMA"] != "Gap.1":
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Name each OTIO clip with a source label")
            shots.append(
                Shot(
                    id=f"otio-{idx + 1:04}",
                    source=name,
                    source_start=start,
                    start=cursor,
                    end=cursor + length,
                )
            )
        cursor += length
    if cursor != timeline.n:
        raise ValueError("OTIO frame count differs from video; conform the edit first")
    tolerance = min(timeline.unit, Fraction(1, 4) / rate)
    for i in range(cursor + 1):
        at = timeline.at(i) if i < cursor else timeline.duration
        if abs(at - i / rate) > tolerance:
            raise ValueError(f"OTIO rate or variable timing mismatch at frame {i}")
    return shots, key


def page(w, offset, limit):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Use offset >= 0, 1 <= limit <= 100")
    w.video.unchanged()
    shots = w.shots
    return dict(
        source=w.video.sha,
        origin="otio" if w.timeline_digest else "manual",
        timeline_digest=w.timeline_digest,
        total=len(shots),
        offset=offset,
        unmapped_frames=w.video.n - sum(s.end - s.start for s in shots),
        items=[s.model_dump() for s in shots[offset : offset + limit]],
    )
