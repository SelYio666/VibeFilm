"""Versioned contracts. Time is a decimal string, frame numbers are integers."""

from __future__ import annotations

import re
from fractions import Fraction
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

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


class Track(Spec):
    """Exactly one input: zero-based audio stream in A, or a local PCM WAV."""

    id: Id
    label: str = Field(default="", max_length=56)
    stream: int | None = Field(default=None, ge=0, le=63)
    wav: str | None = Field(default=None, min_length=1, max_length=1024)
    at_frame: Index | None = None
    delay_ms: int = Field(default=0, ge=-86_400_000, le=86_400_000)

    @model_validator(mode="after")
    def source(self):
        if (self.stream is None) == (self.wav is None):
            raise ValueError("Track needs stream or wav, not both")
        if self.stream is not None and self.at_frame is not None:
            raise ValueError("Only a WAV can be placed at a specific frame")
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
    listen: bool = False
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
    max_audio_seconds: int = Field(default=12, ge=1, le=30)
    max_frames: int = Field(default=48, ge=1, le=300)
    max_pixels: int = Field(default=64000000, ge=100000, le=250000000)
    max_index_frames: int = Field(default=300000, ge=1, le=2000000)


class Span(Spec):
    start: Index
    end: Index

    @model_validator(mode="after")
    def nonempty(self):
        if self.end <= self.start:
            raise ValueError("Expected a nonempty [start, end) interval")
        return self


class Shot(Span):
    id: Id
    source: str = Field(min_length=1, max_length=160)
    source_start: Index = 0
    step_num: int = Field(default=1, ge=-100000, le=100000)
    step_den: int = Field(default=1, ge=1, le=100000)

    def position(self, n):
        return self.source_start + Fraction((n - self.start) * self.step_num, self.step_den)

    @model_validator(mode="after")
    def valid_source(self):
        if not self.source.strip() or self.position(self.end - 1) < 0:
            raise ValueError("Invalid source label or negative source position")
        return self


def ordered(items):
    if any(a.end > b.start for a, b in zip(items, items[1:])):
        raise ValueError("Intervals must be sorted and non-overlapping")
    return items


class Audit(Spec):
    black_max: float = Field(default=0.025, ge=0, le=0.25)
    hold_max: float = Field(default=0.0006, ge=0, le=0.1)
    hold_frames: int = Field(default=8, ge=2, le=100000)
    flash_min: float = Field(default=0.22, gt=0, le=1)
    return_max: float = Field(default=0.045, ge=0, le=1)
    ignore: list[Span] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def thresholds(self):
        ordered(self.ignore)
        if max(self.return_max, self.hold_max) >= self.flash_min:
            raise ValueError("return_max and hold_max must be below flash_min")
        return self


class Repair(Spec):
    version: Literal[1]
    source: str = Field(pattern="^[0-9a-f]{64}$")
    audit_id: str = Field(pattern="^[0-9a-f]{24}$")
    targets: list[Span] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def check(self):
        ordered(self.targets)
        return self


class SoundSettings(Spec):
    quiet_db: float = Field(default=-54, ge=-96, le=-12)
    quiet_ms: int = Field(default=200, ge=20, le=30000)
    jump: float = Field(default=0.65, gt=0, le=2)


RenderScalar = bool | int | float | str | None
RenderParamValue = RenderScalar | list[RenderScalar] | dict[Id, RenderScalar]
_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")


def _check_scalar(value):
    if isinstance(value, str) and len(value) > 512:
        raise ValueError("Render parameter string exceeds 512 characters")


def _check_param_value(value):
    if isinstance(value, list):
        if len(value) > 64:
            raise ValueError("Render parameter list exceeds 64 items")
        for item in value:
            _check_scalar(item)
    elif isinstance(value, dict):
        if len(value) > 32:
            raise ValueError("Render parameter object exceeds 32 keys")
        for key, item in value.items():
            if not _ID_RE.fullmatch(key):
                raise ValueError("Invalid nested render parameter key")
            _check_scalar(item)
    else:
        _check_scalar(value)


def _check_dep_paths(paths):
    if len(set(paths)) != len(paths):
        raise ValueError("Duplicate render dependency path")
    for dep in paths:
        if not dep or len(dep) > 1024 or ":" in dep or "\\" in dep or dep.startswith("/"):
            raise ValueError("Render dependencies must be project-relative paths with / only")
        if ".." in dep.split("/"):
            raise ValueError("Render dependencies cannot traverse parent directories")


class ShotRender(Spec):
    """Typed render binding for one shot. No scripts, shell commands, URLs or import paths."""

    adapter: Id
    scene: str | None = Field(default=None, min_length=1, max_length=160)
    params: dict[Id, RenderParamValue] = Field(default_factory=dict, max_length=64)
    dependencies: list[str] = Field(default_factory=list, max_length=64)
    dependencies_complete: bool = True
    output_context: dict[Id, RenderScalar] = Field(default_factory=dict, max_length=32)

    @model_validator(mode="after")
    def check(self):
        if self.scene is not None and not self.scene.strip():
            raise ValueError("Scene label cannot be blank")
        _check_dep_paths(self.dependencies)
        for value in self.params.values():
            _check_param_value(value)
        for value in self.output_context.values():
            _check_scalar(value)
        return self


class RenderConfig(Spec):
    """Project-level shot rendering configuration and explicit dependency declarations."""

    default_adapter: Id | None = None
    shots: dict[Id, ShotRender] = Field(default_factory=dict, max_length=10000)
    dependencies: list[str] = Field(default_factory=list, max_length=64)
    max_frames: int | None = Field(default=None, ge=1, le=300)
    max_pixels: int | None = Field(default=None, ge=100000, le=250000000)

    @model_validator(mode="after")
    def check(self):
        _check_dep_paths(self.dependencies)
        return self


class RenderRequest(Spec):
    """Typed render plan / execution / external handoff request bound to an approved ticket."""

    version: Literal[1]
    ticket: Repair
    shots: dict[Id, ShotRender] = Field(default_factory=dict, max_length=256)
    repair_cache: bool = False
    max_frames: int | None = Field(default=None, ge=1, le=300)
    max_pixels: int | None = Field(default=None, ge=100000, le=250000000)


class DependencyHash(Spec):
    path: str = Field(min_length=1, max_length=1024)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


class RenderManifestTask(Spec):
    frame: Index
    time: str = Field(min_length=1, max_length=32)
    time_q: str = Field(min_length=1, max_length=64)
    end_q: str = Field(min_length=1, max_length=64)
    pts: int
    time_base: str = Field(min_length=1, max_length=64)
    shot_id: Id
    local_frame: Index
    source_label: str = Field(min_length=1, max_length=160)
    source_q: str = Field(min_length=1, max_length=64)
    source_frame: Index | None = None
    step_q: str = Field(min_length=1, max_length=64)
    width: int = Field(ge=1, le=16384)
    height: int = Field(ge=1, le=16384)
    adapter: Id
    adapter_version: str = Field(min_length=1, max_length=64)
    adapter_kind: Literal["pillow", "external"]
    adapter_status: Literal["implemented", "interface_reserved"]
    scene: str | None = None
    params: dict[Id, RenderParamValue] = Field(default_factory=dict)
    output_context: dict[Id, RenderScalar] = Field(default_factory=dict)
    dependencies: list[DependencyHash] = Field(default_factory=list)
    dependencies_complete: bool
    cacheable: bool
    cache_key: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    cache_status: Literal["hit", "miss", "corrupt", "bypass_uncacheable"]
    expected_file: str = Field(pattern=r"^[0-9]{8}\.png$")


class RenderOutputRules(Spec):
    format: Literal["PNG"] = "PNG"
    mode: Literal["RGB"] = "RGB"
    width: int = Field(ge=1, le=16384)
    height: int = Field(ge=1, le=16384)
    max_file_bytes: int = Field(default=32_000_000, ge=1024, le=32_000_000)
    expected_frame_count: int = Field(ge=1, le=300)
    exact_frames: list[Index] = Field(min_length=1, max_length=300)


class RenderBudget(Spec):
    max_frames: int = Field(ge=1, le=300)
    max_pixels: int = Field(ge=100000, le=250000000)
    requested_frames: int = Field(ge=1, le=300)
    requested_pixels: int = Field(ge=1)
    cache_hit_frames: int = Field(ge=0)
    render_frames: int = Field(ge=0)
    render_pixels: int = Field(ge=0)
    corrupt_cache_frames: int = Field(ge=0)
    bypass_cache_frames: int = Field(ge=0)


class RenderManifest(Spec):
    """Standalone render task manifest for local audit or external renderer handoff."""

    version: Literal[1]
    engine: str = Field(min_length=1, max_length=32)
    execution: Literal["local_or_external", "external_handoff_only"]
    plan_id: str = Field(pattern="^[0-9a-f]{24}$")
    repair_plan_id: str = Field(pattern="^[0-9a-f]{24}$")
    source: str = Field(pattern="^[0-9a-f]{64}$")
    protected_frames: int = Field(ge=0)
    protected_neighbors: list[Index]
    budget: RenderBudget
    output_validation: RenderOutputRules
    tasks: list[RenderManifestTask] = Field(min_length=1, max_length=300)
    checksum: str = Field(pattern="^[0-9a-f]{64}$")


class SoundTicket(Spec):
    version: Literal[1]
    source: str = Field(pattern="^[0-9a-f]{64}$")
    track: Id
    sound_id: str = Field(pattern="^[0-9a-f]{24}$")
    window: Span
    targets: list[Span] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def check(self):
        ordered(self.targets)
        if self.targets[0].start < self.window.start or self.targets[-1].end > self.window.end:
            raise ValueError("Targets must be inside the sound window")
        return self


class Project(Spec):
    version: Literal[1]
    title: str = Field(default="VibeFilm", min_length=1, max_length=100)
    video: str = Field(min_length=1, max_length=1024)
    allow_preview: bool = False
    frame_patches: str | None = Field(default=None, min_length=1, max_length=256)
    subtitles: str | None = Field(default=None, min_length=1, max_length=1024)
    reference: str | None = Field(default=None, min_length=1, max_length=1024)
    tracks: list[Track] = Field(default_factory=list, max_length=6)
    cues: list[Cue] = Field(default_factory=list, max_length=5000)
    timeline: str | None = Field(default=None, min_length=1, max_length=1024)
    sound: SoundSettings = Field(default_factory=SoundSettings)
    shots: list[Shot] = Field(default_factory=list, max_length=10000)
    render: RenderConfig | None = None
    audit: Audit = Field(default_factory=Audit)
    scan: Scan = Field(default_factory=Scan)
    defaults: Settings = Field(default_factory=Settings)
    profiles: dict[Id, Options] = Field(default_factory=dict, max_length=32)
    limits: Limits = Field(default_factory=Limits)

    @model_validator(mode="after")
    def valid(self):
        if self.shots and self.timeline:
            raise ValueError("Use timeline or manual shots, not both")
        ordered(self.shots)
        if len({x.id for x in self.shots}) != len(self.shots):
            raise ValueError("Duplicate shot id")
        if len({x.id for x in self.cues}) != len(self.cues):
            raise ValueError("Duplicate cue id")
        if len({t.id for t in self.tracks}) != len(self.tracks):
            raise ValueError("Duplicate track id")
        if self.render is not None:
            if self.render.max_frames is not None and self.render.max_frames > self.limits.max_frames:
                raise ValueError("render.max_frames cannot exceed limits.max_frames")
            if self.render.max_pixels is not None and self.render.max_pixels > self.limits.max_pixels:
                raise ValueError("render.max_pixels cannot exceed limits.max_pixels")
        for config in [self.defaults, *[self.settings(k) for k in self.profiles]]:
            if config.listen and not self.tracks:
                raise ValueError("listen requires at least one track")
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


class Region(Spec):
    """Normalized edges in displayed A, excluding letterboxing."""

    x0: float = Field(ge=0, lt=1)
    y0: float = Field(ge=0, lt=1)
    x1: float = Field(gt=0, le=1)
    y1: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def positive(self):
        if self.x0 >= self.x1 or self.y0 >= self.y1:
            raise ValueError("Region needs positive width and height")
        return self


class Note(Spec):
    frame: Index
    region: Region | None = None
    track: Id | None = None
    text: str = Field(default="", max_length=2048)

    @model_validator(mode="after")
    def nonempty(self):
        if not self.text.strip() and self.region is None:
            raise ValueError("Empty note")
        return self


class Notes(Spec):
    version: Literal[1]
    source: str = Field(pattern="^[0-9a-f]{64}$")
    run_id: str = Field(pattern="^[0-9a-f]{24}$")
    notes: list[Note] = Field(max_length=300)


class Packet(Spec):
    version: Literal[1]
    selection: Selection
    tracks: list[Id] = Field(max_length=2)
    question: str = Field(min_length=1, max_length=600)
    max_bytes: int = Field(default=12_000_000, ge=1024, le=24_000_000)

    @model_validator(mode="after")
    def explicit(self):
        if not self.question.strip() or len(self.tracks) != len(set(self.tracks)):
            raise ValueError("Use a review question and distinct track IDs (or [] for pictures only)")
        return self


class PacketNotes(Spec):
    version: Literal[1]
    packet_id: str = Field(pattern="^[0-9a-f]{24}$")
    notes: list[Note] = Field(max_length=300)


class PacketStep(Spec):
    id: Id
    op: Literal["packet"]
    request: Packet


class ReviewStep(Spec):
    id: Id
    op: Literal["review"]
    selection: Selection


class AuditStep(Spec):
    id: Id
    op: Literal["audit"]
    kind: Literal["all", "black", "hold", "flash"] = "all"
    limit: int = Field(default=8, ge=1, le=30)
    offset: Index = 0
    report: bool = False
    compare: bool = False

    @model_validator(mode="after")
    def needs_report(self):
        if self.compare and not self.report:
            raise ValueError("Comparison needs an audit report")
        return self


class SoundStep(Spec):
    id: Id
    op: Literal["sound"]
    track: Id
    against: Id | None = None
    start: Index = 0
    end: Index | None = None
    report: bool = False


class CheckStep(Spec):
    id: Id
    op: Literal["verify"]
    ticket: Repair


class RenderStep(Spec):
    id: Id
    op: Literal["render"]
    ticket: Repair
    shots: dict[Id, ShotRender] = Field(default_factory=dict, max_length=256)
    repair_cache: bool = False


class PatchStep(Spec):
    id: Id
    op: Literal["patch"]
    audio_track: Id | None = None
    render_set: str | None = Field(default=None, pattern="^[0-9a-f]{24}$")
    allow_stale_render_set: bool = False
    ticket: Repair

    @model_validator(mode="after")
    def stale_requires_set(self):
        if self.allow_stale_render_set and self.render_set is None:
            raise ValueError("allow_stale_render_set requires render_set")
        return self


class AudioCheckStep(Spec):
    id: Id
    op: Literal["sound_verify"]
    ticket: SoundTicket
    against: Id


FlowStep = Annotated[
    ReviewStep
    | AuditStep
    | SoundStep
    | CheckStep
    | RenderStep
    | PatchStep
    | AudioCheckStep
    | PacketStep,
    Field(discriminator="op"),
]


class Flow(Spec):
    version: Literal[1]
    name: str = Field(default="VibeFilm", min_length=1, max_length=80)
    steps: list[FlowStep] = Field(min_length=1, max_length=12)
    max_images: int = Field(default=96, ge=1, le=300)
    max_pixels: int = Field(default=96_000_000, ge=100_000, le=250_000_000)
    max_audio_bytes: int = Field(default=32_000_000, ge=0, le=96_000_000)

    @model_validator(mode="after")
    def unique(self):
        if len({s.id for s in self.steps}) != len(self.steps):
            raise ValueError("Step ids must be unique")
        if any(s.op == "patch" for s in self.steps[:-1]):
            raise ValueError("Only the last step may be a patch")
        if any(s.op == "render" for s in self.steps[:-1]):
            raise ValueError("Only the last step may be a render")
        return self
