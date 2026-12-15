"""Import a bounded, plain UTF-8 SubRip sidecar as named entry markers."""

import re

from .spec import Cue, seconds

STAMP = r"(\d{2,5}:\d\d:\d\d[,.]\d{3})"
SPAN = re.compile(rf"{STAMP}\s*-->\s*{STAMP}")


def read_srt(path):
    if path.stat().st_size > 4_000_000:
        raise ValueError("SRT exceeds 4 MB")
    raw = path.read_text("utf-8-sig").strip()
    result = []
    for i, block in enumerate(re.split(r"\n[ \t]*\n+", raw), 1):
        if i > 5000:
            raise ValueError("More than 5000 SRT entries")
        lines = [s.strip() for s in block.splitlines()]
        if lines and lines[0].isdigit():
            lines.pop(0)
        match = SPAN.fullmatch(lines[0]) if lines else None
        if not match or len(lines) < 2 or any("-->" in line for line in lines[1:]):
            raise ValueError(f"Invalid SRT block {i}")
        start, end = (v.replace(",", ".") for v in match.groups())
        if seconds(start) >= seconds(end):
            raise ValueError(f"Empty SRT span {i}")
        result.append(Cue(id=f"srt-{i}", time=start, title=" ".join(lines[1:])[:120]))
    return result
