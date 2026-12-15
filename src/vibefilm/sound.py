"""Bounded PCM evidence, in native sample coordinates relative to the first video PTS."""

from __future__ import annotations

import base64
import hashlib
import json
import math
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from heapq import nsmallest
from importlib.resources import files
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np

from . import __version__
from .audio import audio_plan, read_pcm
from .audit import Locator, binding
from .media import digest, folder, write_json
from .spec import SoundTicket, Span, clock


@dataclass
class Clip:
    meta: dict
    pcm: np.ndarray
    coverage: list[tuple[int, int]]
    edges: list[int]
    window: Span
    key: str

    @property
    def complete(self):
        return self.coverage == [(0, len(self.pcm))]

    def frame(self, index):
        return self.window.start + bisect_right(self.edges, int(index)) - 1


def load(w, track, span, report=False):
    t = w.video
    if span.end > t.n:
        raise ValueError("Sound window outside video")
    spec = next((s for s in w.config.tracks if s.id == track), None)
    if not spec:
        raise ValueError("Choose a configured track ID")
    rows = [t.row(i, 48000) for i in (span.start, span.end - 1)]
    config = w.config.model_copy(update={"tracks": [spec]})
    (meta,) = audio_plan(w.root, t, config, rows, scan=not report)
    rate = meta["rate"]
    if span.end - span.start > 50000:
        raise ValueError("Too many frames in sound window")
    edges = [round(t.at(i) * rate) - meta["start_sample"] for i in range(span.start, span.end)] + [
        meta["samples"]
    ]
    if any(b <= a for a, b in zip(edges, edges[1:])):
        raise ValueError("Ambiguous frame boundaries at this sample rate")
    data, coverage = read_pcm(w.root, t, spec, meta)
    pcm = np.frombuffer(data, dtype="<i2").reshape(-1, meta["channels"])
    key = digest(
        [
            binding(w),
            span.model_dump(),
            meta,
            coverage,
            hashlib.sha256(data).hexdigest(),
            spec.model_dump(),
            w.config.sound.model_dump(),
        ]
    )[:24]
    return Clip(meta, pcm, coverage, edges, span, key)


def load_pair(w, track, against, span, report=False):
    a = load(w, track, span, report)
    if against is None:
        return a, None
    if track == against:
        raise ValueError("Choose two different tracks")
    b = load(w, against, span, report)
    if any(a.meta[k] != b.meta[k] for k in ("rate", "channels", "samples")):
        raise ValueError("Track comparison requires matching rates and channel counts")
    return a, b


def block_energy(pcm, size, offset=0):
    # Squared full-scale normalized RMS. Cast before multiplication to avoid int16 wrap.
    x = pcm.astype(np.float32) / 32768
    energy = np.mean(x * x, axis=1)
    # Anchor the grid to video time, not the requested clip. Retain partial
    # blocks at the window edges without counting synthetic padding.
    edges = np.r_[0, np.arange(size - offset % size, len(x), size, dtype=np.int64), len(x)]
    return np.add.reduceat(energy, edges[:-1], dtype=np.float64) / np.diff(edges), edges


def runs(mask):
    borders = np.flatnonzero(np.diff(mask, prepend=False, append=False))
    for i, j in borders.reshape(-1, 2):
        yield int(i), int(j)


def detect(clip, settings):
    """Intervals are relative to the requested window; missing samples never count as quiet."""
    rate = clip.meta["rate"]
    step = round(rate * 0.01)
    last = 0
    for lo, hi in clip.coverage:
        if lo > last:
            yield "gap", last, lo, None
        data = clip.pcm[lo:hi]
        energy, grid = block_energy(data, step, clip.meta["start_sample"] + lo)
        for a, b in runs(energy <= 10 ** (settings.quiet_db / 10)):
            start = lo + int(grid[a])
            end = lo + int(grid[b])
            if (end - start) * 1000 >= settings.quiet_ms * rate:
                yield (
                    "quiet",
                    start,
                    end,
                    round(10 * math.log10(max(1e-12, float(energy[a:b].max()))), 2),
                )
        # Group impulses at most 20 ms apart; preserve exact first and last right-hand samples.
        delta = np.max(np.abs(np.diff(data.astype(np.int32), axis=0)), axis=1)
        hits = np.flatnonzero(delta >= settings.jump * 32768)
        if hits.size:
            starts = np.r_[0, np.flatnonzero(np.diff(hits) > rate // 50) + 1]
            for first, stop in zip(starts, [*starts[1:], len(hits)]):
                a, b = int(hits[first]), int(hits[stop - 1])
                yield "jump", lo + a + 1, lo + b + 2, round(float(delta[a : b + 1].max()) / 32768, 6)
        last = hi
    if last < len(clip.pcm):
        yield "gap", last, len(clip.pcm), None


def delay(a, b):
    """Correlate ~1 ms RMS envelopes over a fixed overlap. Reject ambiguous/repeated peaks."""
    if len(a.coverage) != 1 or len(b.coverage) != 1:
        return None
    lo = max(a.coverage[0][0], b.coverage[0][0])
    hi = min(a.coverage[0][1], b.coverage[0][1])
    rate = a.meta["rate"]
    size = round(rate / 1000)
    bound = round(0.25 * rate / size)
    if hi - lo < rate:
        return None
    x, y = [np.sqrt(block_energy(c.pcm[lo:hi], size)[0]) for c in (a, b)]
    x = x[bound:-bound]
    x -= x.mean()
    n = len(x)
    if x.std() < 1e-4:
        return None

    # Sliding Pearson coefficients without allocating a lag-by-sample matrix.
    def sums(z):
        p = np.r_[0, np.cumsum(z)]
        return p[n:] - p[:-n]

    scale = np.sqrt(np.maximum(0, sums(y * y) - sums(y) ** 2 / n)) * np.linalg.norm(x)
    size_fft = 1 << (len(y) + n - 2).bit_length()
    corr = np.fft.irfft(np.fft.rfft(y, size_fft) * np.fft.rfft(x[::-1], size_fft), size_fft)[
        n - 1 : len(y)
    ]
    scores = np.divide(corr, scale, out=np.zeros_like(corr), where=scale > 1e-9)
    best = int(scores.argmax())
    score = float(scores[best])
    other = scores[np.abs(np.arange(len(scores)) - best) > round(0.025 * rate / size)]
    if score < 0.65 or score - other.max() < 0.04 or best in (0, len(scores) - 1):
        return None
    return dict(
        b_later_ms=round((best - bound) * size * 1000 / rate, 3),
        similarity=round(min(1.0, score), 4),
        resolution_ms=round(size * 1000 / rate, 3),
    )


def summarize(clip, settings, locator):
    meta = clip.meta
    rate = meta["rate"]
    base = meta["start_sample"]
    totals = Counter(quiet=0, jump=0, gap=0)
    items = []

    def counted():
        for event in detect(clip, settings):
            totals[event[0]] += 1
            yield event

    for kind, a, b, value in nsmallest(100, counted(), key=lambda e: e[1]):
        start = clip.frame(a)
        end = clip.frame(b - 1) + 1
        items.append(
            dict(
                kind=kind,
                start=start,
                end=end,
                first_sample=a + base,
                end_sample=b + base,
                time=clock(Fraction(a + base, rate)),
                duration_ms=round((b - a) * 1000 / rate, 3),
                value=value,
                location=locator.at(start),
                selection=dict(frame=start, radius=0, step=1),
            )
        )
    return dict(
        id=meta["id"],
        label=meta["label"],
        source=meta["source"],
        sound_id=clip.key,
        complete=clip.complete,
        counts=dict(totals),
        truncated=sum(totals.values()) > len(items),
        items=items,
        peak=round(float(np.max(np.abs(clip.pcm.astype(np.int32)))) / 32768, 6),
    )


def audit(w, track, start=0, end=None, against=None, report=False):
    span = Span(start=start, end=w.video.n if end is None else end)
    a, b = load_pair(w, track, against, span, report)
    tracks = [a, b] if b else [a]
    loc = Locator(w)
    info = dict(
        version=1,
        engine=__version__,
        language=w.config.defaults.language,
        title=w.config.title,
        source=w.video.sha,
        track=track,
        sound_id=a.key,
        window=span.model_dump(),
        rate=a.meta["rate"],
        channels=a.meta["channels"],
        start_sample=a.meta["start_sample"],
        samples=len(a.pcm),
        settings=w.config.sound.model_dump(),
        tracks=[summarize(c, w.config.sound, loc) for c in tracks],
        delay=delay(a, b) if b else None,
    )
    if report:
        info["artifacts"] = export(w, info, tracks)
    return info


def export(w, info, tracks):
    template = files("vibefilm").joinpath("sound.html").read_text("utf8")
    out = folder(folder(w.workspace, "sound"), digest([template, info])[:24])
    data = dict(
        info, edges=tracks[0].edges, clips=[base64.b64encode(c.pcm).decode("ascii") for c in tracks]
    )
    payload = json.dumps(data, allow_nan=False, ensure_ascii=True, separators=(",", ":")).replace(
        "<", r"\u003c"
    )
    write_json(out / "sound.json", info)
    temp = NamedTemporaryFile(dir=out, delete=False)
    try:
        with temp:
            temp.write(template.replace("@@DATA@@", payload).encode("utf8"))
        Path(temp.name).replace(out / "sound.html")
    finally:
        Path(temp.name).unlink(missing_ok=True)
    return {name: (out / name).relative_to(w.root).as_posix() for name in ("sound.json", "sound.html")}


def verification_pair(w, job, against):
    if not against:
        raise ValueError("Specify a revision track")
    a, b = load_pair(w, job.track, against, job.window)
    if job.source != w.video.sha or job.sound_id != a.key:
        raise ValueError("Stale audio ticket: check video, timeline, track, window or settings")
    if not (a.complete and b.complete):
        raise ValueError("Cannot verify missing audio coverage; choose a shared window")
    return a, b


def verify(w, ticket, against):
    job = SoundTicket.model_validate(ticket)
    a, b = verification_pair(w, job, against)
    diff = np.any(a.pcm != b.pcm, axis=1)
    targets = []
    allowed = np.zeros(len(diff), dtype=bool)
    for r in job.targets:
        i = a.edges[r.start - job.window.start]
        j = a.edges[r.end - job.window.start]
        allowed[i:j] = True
        targets.append(dict(**r.model_dump(), changed_samples=int(diff[i:j].sum())))
    outside = diff & ~allowed
    unexpected = int(outside.sum())
    examples = []
    for idx in range(0, len(outside), 32768):
        for i in np.flatnonzero(outside[idx : idx + 32768])[: 16 - len(examples)]:
            examples.append(dict(sample=int(idx + i) + a.meta["start_sample"], frame=a.frame(idx + i)))
        if len(examples) == 16:
            break
    pending = []
    count = 0
    for kind, i, j, _ in detect(b, w.config.sound):
        # The left sample also participates in a jump at the first protected sample after a target.
        if allowed[max(0, i - int(kind == "jump")) : j].any():
            count += 1
            if len(pending) < 16:
                pending.append(dict(kind=kind, start=b.frame(i), end=b.frame(j - 1) + 1))
    return dict(
        passed=unexpected == 0 and all(r["changed_samples"] for r in targets) and count == 0,
        comparison="native-rate signed PCM16, any channel; selected window only",
        source=job.source,
        window=job.window.model_dump(),
        whole_video=job.window.start == 0 and job.window.end == w.video.n,
        track=job.track,
        against=against,
        sound_id=a.key,
        revision_id=b.key,
        rate=a.meta["rate"],
        channels=a.meta["channels"],
        checked_samples=len(diff),
        protected_samples=int((~allowed).sum()),
        targets=targets,
        unexpected_count=unexpected,
        unexpected_sample=examples,
        remaining_count=count,
        remaining_sample=pending,
    )
