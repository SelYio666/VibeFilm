"""Versioned contracts. Time is a decimal string, frame numbers are integers."""

from __future__ import annotations

import re
from fractions import Fraction
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Id = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")]
Index = Annotated[int, Field(ge=0, le=99999999)]
Time = Annotated[str, Field(pattern=r"^(?:\d{1,5}:)?(?:\d{1,5}:)?\d{1,7}(?:\.\d{1,9})?$")]


def seconds(text: str) -> Fraction:
    parts = text.split(":")
    if not re.fullmatch(r"\d+(?::\d+){0,2}(?:\.\d{1,9})?", text):
        raise ValueError("Use seconds, MM:SS.xxx or HH:MM:SS.xxx")
    value = Fraction(0)
    for n, part in enumerate(parts):
        x = Fraction(part)
        if n and x >= 60:
            raise ValueError("Minutes/seconds outside clock range")
        value = value * 60 + x
    return value


def clock(value: Fraction) -> str:
    m, ms = divmod(round(value * 1000), 1000)
    m, s = divmod(m, 60)
    h, m = divmod(m, 60)
    return f"{h:02}:{m:02}:{s:02}.{ms:03}"


class Spec(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True
    )


class Cue(Spec):
    id: Id
    title: str = Field(default="", max_length=120)
    frame: Index | None = None
    time: Time | None = None

    @model_validator(mode="after")
    def one(self):
        if (self.frame is None) == (self.time is None):
            raise ValueError("Cue needs exactly one of frame or time")
        if self.time is not None:
            seconds(self.time)
        return self


class Options(Spec):
    """Profile override. Only explicitly supplied keys are applied."""

    radius: int = Field(default=3, ge=0, le=150)
    step: int = Field(default=1, ge=1, le=100000)
    width: int = Field(default=800, ge=120, le=3840)
    format: Literal["jpg", "png"] = "jpg"
    quality: int = Field(default=90, ge=40, le=100)
    columns: int = Field(default=4, ge=1, le=8)
    sheet: bool = True
    viewer: bool = True
    language: Literal["zh", "en"] = "zh"
    compare: Literal["off", "time", "frame"] = "off"
    offset_ms: int = Field(default=0, ge=-86400000, le=86400000)
    sample_rate: int = Field(default=48000, ge=8000, le=384000)


class Settings(Options):
    @model_validator(mode="after")
    def offset(self):
        if self.offset_ms and self.compare != "time":
            raise ValueError("offset_ms requires compare=time")
        return self


class Scan(Spec):
    cuts: bool = True
    threshold: float = Field(default=0.20, gt=0, le=1)
    min_gap: int = Field(default=10, ge=1, le=100000)
    hash_on_read: bool = False


class Limits(Spec):
    max_frames: int = Field(default=48, ge=1, le=300)
    max_pixels: int = Field(default=64000000, ge=100000, le=250000000)
    max_index_frames: int = Field(default=300000, ge=1, le=2000000)


class Project(Spec):
    version: Literal[1]
    title: str = Field(default="VibeFilm", min_length=1, max_length=100)
    video: str = Field(min_length=1, max_length=1024)
    allow_preview: bool = False
    subtitles: str | None = Field(default=None, min_length=1, max_length=1024)
    reference: str | None = Field(default=None, min_length=1, max_length=1024)
    cues: list[Cue] = Field(default_factory=list, max_length=5000)
    scan: Scan = Field(default_factory=Scan)
    defaults: Settings = Field(default_factory=Settings)
    profiles: dict[Id, Options] = Field(default_factory=dict, max_length=32)
    limits: Limits = Field(default_factory=Limits)

    @model_validator(mode="after")
    def valid(self):
        if len({x.id for x in self.cues}) != len(self.cues):
            raise ValueError("Duplicate cue id")
        for config in [self.defaults, *[self.settings(k) for k in self.profiles]]:
            if config.compare != "off" and not self.reference:
                raise ValueError("Comparison requires reference")
        return self

    def settings(self, profile=None, overrides=None):
        if profile is not None and profile not in self.profiles:
            raise ValueError("Unknown profile")
        return Settings.model_validate(
            self.defaults.model_dump()
            | (self.profiles[profile].model_dump(exclude_unset=True) if profile is not None else {})
            | (overrides or {})
        )


class Selection(Spec):
    frame: Index | None = None
    time: Time | None = None
    cue: Id | None = None
    cut: Index | None = None
    chapter: Index | None = None
    start: Index | None = None
    end: Index | None = None
    profile: Id | None = None
    radius: int | None = Field(default=None, ge=0, le=150)
    step: int | None = Field(default=None, ge=1, le=100000)

    @model_validator(mode="after")
    def check(self):
        if (
            sum(
                x is not None
                for x in (self.frame, self.time, self.cue, self.cut, self.chapter, self.start)
            )
            != 1
        ):
            raise ValueError("Choose frame, time, cue, cut, chapter or [start,end)")
        if (self.start is None) != (self.end is None):
            raise ValueError("Range needs start AND end")
        if self.start is not None and (self.start >= self.end or self.radius is not None):
            raise ValueError("Explicit range must be nonempty, without radius")
        if self.time is not None:
            seconds(self.time)
        return self


class Batch(Spec):
    version: Literal[1]
    jobs: dict[Id, Selection] = Field(min_length=1, max_length=16)
    max_images: int = Field(default=96, ge=1, le=300)
    max_pixels: int = Field(default=96_000_000, ge=100_000, le=250_000_000)


class Note(Spec):
    frame: Index
    text: str = Field(min_length=1, max_length=2048)

    @field_validator("text")
    @classmethod
    def nonempty(cls, v):
        if not v.strip():
            raise ValueError("Empty note")
        return v


class Notes(Spec):
    version: Literal[1]
    source: str = Field(pattern="^[0-9a-f]{64}$")
    run_id: str = Field(pattern="^[0-9a-f]{24}$")
    notes: list[Note] = Field(max_length=300)
