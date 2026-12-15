"""Bounded native-rate audio aligned to the first displayed video frame."""

import sys
import wave
from fractions import Fraction

import av

from .media import fingerprint, local, video


def audio_plan(root, timeline, config, rows, *, scan=False):
    start = Fraction(rows[0]["time_q"])
    end = Fraction(rows[-1]["end_q"])
    if scan and end - start > 60:
        raise ValueError("Sound scan exceeds 60 seconds; select a smaller frame window")
    if not scan and end - start > config.limits.max_audio_seconds:
        raise ValueError("Audio span exceeds max_audio_seconds; choose a shorter interval")
    result = []
    for i, spec in enumerate(config.tracks):
        # Positive delay means the sound occurs later on A, not a seek into the input.
        placement = Fraction(spec.delay_ms, 1000)
        if spec.wav is not None:
            path = local(root, spec.wav, wav=True)
            if spec.at_frame is not None:
                if spec.at_frame >= timeline.n:
                    raise ValueError("WAV anchor beyond video end")
                placement += timeline.at(spec.at_frame)
            try:
                with wave.open(str(path), "rb") as source:
                    rate, channels = source.getframerate(), source.getnchannels()
                    if source.getsampwidth() != 2 or source.getcomptype() != "NONE":
                        raise ValueError("Use 16-bit PCM WAV")
                    available = source.getnframes()
            except (wave.Error, EOFError) as e:
                raise ValueError("Invalid PCM WAV") from e
            sha = fingerprint(path)
        else:
            streams = timeline.info["audio"]
            if spec.stream >= len(streams):
                raise ValueError("Audio stream not present in A")
            meta = streams[spec.stream]
            rate, channels = meta["rate"], meta["channels"]
            sha = timeline.sha
        if not rate or not 8000 <= rate <= 96000 or channels not in (1, 2):
            raise ValueError("Review supports mono/stereo 8–96 kHz only")
        first = round(start * rate)
        count = round(end * rate) - first
        if count < 1:
            raise ValueError("Audio window shorter than one sample")
        input_start = first - round(placement * rate)
        if spec.wav and (input_start >= available or input_start + count <= 0):
            raise ValueError(f"Track {spec.id} outside review window; check at_frame or delay_ms")
        result.append(
            dict(
                id=spec.id,
                label=spec.label or spec.id,
                stream=spec.stream,
                source=sha,
                rate=rate,
                channels=channels,
                samples=count,
                start_sample=first,
                input_start=input_start,
                file=f"track_{i:02d}.wav",
            )
        )
    return result


def _wav(root, spec, track, pcm):
    path = local(root, spec.wav, wav=True)
    start = track["input_start"]
    stride = 2 * track["channels"]
    try:
        with wave.open(str(path), "rb") as source:
            first = max(start, 0)
            length = min(start + track["samples"], source.getnframes()) - first
            if length <= 0:
                raise ValueError("WAV span changed")
            source.setpos(first)
            block = source.readframes(length)
            if len(block) != length * stride:
                raise ValueError("Truncated WAV")
            offset = (first - start) * stride
            pcm[offset : offset + len(block)] = block
    except (wave.Error, EOFError) as e:
        raise ValueError("Invalid WAV") from e
    if fingerprint(path) != track["source"]:
        raise ValueError("WAV changed during extraction")
    return [(first - start, first - start + length)]


def _stream(timeline, track, pcm):
    rate = track["rate"]
    stride = track["channels"] * 2
    origin = timeline.pts[0] * timeline.unit
    start = track["input_start"]
    end = start + track["samples"]
    coverage = []
    with video(timeline.path) as (obj, _):
        stream = obj.streams.audio[track["stream"]]
        # Start from the same decoder state for every window. Seeking with a fixed
        # preroll can yield different PCM at the same timestamp (notably AAC).
        # Only retain samples that overlap the requested interval.
        converter = av.AudioResampler(format="s16", layout=stream.layout, rate=rate)
        expected = None
        for frame in obj.decode(stream):
            if (
                frame.pts is None
                or not frame.time_base
                or frame.sample_rate != rate
                or len(frame.layout.channels) != track["channels"]
            ):
                raise ValueError("Audio timestamp missing or format changed")
            position = round((frame.pts * frame.time_base - origin) * rate)
            # Coarse time bases (e.g. 1 ms) round successive frame boundaries.
            # Keep contiguous samples when the deviation fits timestamp precision.
            if expected is not None and abs(position - expected) <= max(
                0, round(frame.time_base * rate) - 1
            ):
                position = expected
            if expected is not None and position < expected:
                raise ValueError("Overlapping audio timestamps; normalize the source")
            expected = position + frame.samples
            if position >= end:
                break
            left = max(start, position)
            right = min(end, position + frame.samples)
            if right <= left:
                continue
            buffers = converter.resample(frame)
            if len(buffers) != 1 or buffers[0].samples != frame.samples:
                raise ValueError("Unexpected change in decoded audio length")
            block = bytes(buffers[0].planes[0])[(left - position) * stride : (right - position) * stride]
            if sys.byteorder == "big":
                block = bytes(b for pair in zip(block[1::2], block[::2]) for b in pair)
            pcm[(left - start) * stride : (right - start) * stride] = block
            if coverage and coverage[-1][1] == left - start:
                coverage[-1] = (coverage[-1][0], right - start)
            else:
                coverage.append((left - start, right - start))
                if len(coverage) > 10000:
                    raise ValueError("Too many discontinuities in audio stream")
    if not coverage:
        raise ValueError("No timestamped audio overlaps this window")
    return coverage


def read_pcm(root, timeline, spec, track):
    pcm = bytearray(2 * track["channels"] * track["samples"])
    spans = _wav(root, spec, track, pcm) if spec.wav else _stream(timeline, track, pcm)
    timeline.unchanged()
    return pcm, spans


def render_tracks(root, timeline, config, tracks, dest):
    for spec, track in zip(config.tracks, tracks, strict=True):
        pcm, _ = read_pcm(root, timeline, spec, track)
        with wave.open(str(dest / track["file"]), "wb") as output:
            output.setparams((track["channels"], 2, track["rate"], 0, "NONE", "not compressed"))
            output.writeframes(pcm)
