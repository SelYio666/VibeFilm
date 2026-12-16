"""Trusted host-side Python/Pillow adapter for the original Ridgeline sample scene.

Kept strictly outside the installed vibefilm core package so vibefilm never depends on examples/.
"""

from __future__ import annotations

import json
from typing import Literal

from PIL import Image, ImageDraw
from pydantic import Field

from vibefilm.renderers import FrameRenderRequest, PillowAdapter, RendererRegistry, default_registry
from vibefilm.spec import Spec

DEFAULT_DAY = dict(
    sky="#ffd394",
    sun="#ffedb7",
    far="#e39060",
    near="#bb5743",
    rock="#69364a",
    ink="#2b273e",
    cabin="#fc623f",
)
DEFAULT_NIGHT = dict(
    sky="#163657",
    sun="#ffe8b4",
    far="#345777",
    near="#24465c",
    rock="#102a42",
    ink="#081d31",
    cabin="#fc623f",
)


class RidgelineParams(Spec):
    """Strongly-typed parameters for the Ridgeline Pillow adapter."""

    mood: Literal["day", "night"] = "day"
    sky: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    sun: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    cabin: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    star_count: int = Field(default=48, ge=0, le=200)
    moon_shift_x: int = Field(default=0, ge=-60, le=60)


def _load_palette_override(req: FrameRenderRequest) -> dict[str, str]:
    override: dict[str, str] = {}
    for rel, path, _ in req.dependencies:
        if rel.endswith(".json"):
            data = json.loads(path.read_text("utf-8"))
            if isinstance(data, dict):
                for key in ("sky", "sun", "far", "near", "rock", "ink", "cabin"):
                    val = data.get(key)
                    if isinstance(val, str) and len(val) == 7 and val.startswith("#"):
                        override[key] = val
    return override


def draw_ridgeline(req: FrameRenderRequest, *, call_log: list[dict] | None = None) -> Image.Image:
    """Render one Ridgeline frame from exact source_frame, typed params and declared dependencies."""
    if req.source_frame is None:
        raise ValueError("Ridgeline adapter requires an integral source_frame")
    if (req.width, req.height) != (640, 360):
        raise ValueError(f"Ridgeline adapter expects 640x360, got {(req.width, req.height)}")
    n = req.source_frame
    p = req.params
    night = p["mood"] == "night"
    palette = dict(DEFAULT_NIGHT if night else DEFAULT_DAY)
    palette.update(_load_palette_override(req))
    for key in ("sky", "sun", "cabin"):
        if p.get(key) is not None:
            palette[key] = p[key]

    sky = palette["sky"]
    sun = palette["sun"]
    far = palette["far"]
    near = palette["near"]
    rock = palette["rock"]
    ink = palette["ink"]
    cabin = palette["cabin"]

    im = Image.new("RGB", (640, 360), sky)
    d = ImageDraw.Draw(im)
    if night:
        for i in range(p["star_count"]):
            x, y = (83 * i + 211) % 640, (i * i * 23) % 155
            d.rectangle((x, y, x + 1, y + 1), sun)
    shift = p["moon_shift_x"] if night else 0
    d.ellipse((413 + shift, 35, 523 + shift, 145), sun)
    if night:
        d.ellipse((399 + shift, 29, 499 + shift, 129), sky)
    d.polygon(
        [
            (0, 209),
            (95, 100),
            (117, 117),
            (159, 78),
            (292, 215),
            (419, 140),
            (454, 168),
            (550, 81),
            (640, 157),
            (640, 360),
            (0, 360),
        ],
        far,
    )
    d.polygon(
        [(0, 175), (120, 244), (227, 156), (353, 258), (539, 174), (640, 210), (640, 360), (0, 360)],
        near,
    )
    d.polygon([(0, 222), (176, 297), (302, 250), (364, 278), (640, 158), (640, 360), (0, 360)], rock)
    d.polygon([(0, 278), (172, 352), (392, 313), (640, 247), (640, 360), (0, 360)], ink)
    for x in [12, 48, 62, 113, 505, 528, 559, 598, 619]:
        y = 290 + x // 3 if x < 200 else 270 - (x - 500) // 4
        d.polygon([(x - 19, y + 10), (x, y - 35 - x % 33), (x + 19, y + 10)], ink)
    d.line((0, 137, 640, 41), ink, 3)
    x = 63 + round(4.3 * n)
    y = 137 - round(0.15 * x)
    d.line((x, y, x, y + 36), ink, 5)
    d.line((x - 13, y + 2, x + 13, y - 2), ink, 7)
    d.rounded_rectangle((x - 42, y + 29, x + 42, y + 100), radius=14, fill=cabin, outline=ink, width=4)
    for dx in (-32, -9, 14):
        d.rounded_rectangle((x + dx, y + 40, x + dx + 18, y + 70), radius=4, fill=sun if night else ink)
    d.line((x - 39, y + 80, x + 39, y + 80), sun, 4)

    if call_log is not None:
        call_log.append(
            dict(
                frame=req.frame,
                shot_id=req.shot_id,
                source_frame=req.source_frame,
                params=dict(req.params),
            )
        )
    return im


def ridgeline_adapter(*, call_log: list[dict] | None = None, version: str = "1.0.0") -> PillowAdapter:
    return PillowAdapter(
        id="pillow-ridgeline",
        version=version,
        draw=lambda req: draw_ridgeline(req, call_log=call_log),
        param_model=RidgelineParams,
        sources=("ridgeline",),
        description="Original Ridgeline cable-car Python/Pillow scene renderer (host-registered)",
        deterministic=True,
        declared_dependencies_complete=True,
    )


def ridgeline_registry(
    *, call_log: list[dict] | None = None, version: str = "1.0.0"
) -> RendererRegistry:
    reg = default_registry()
    reg.register(ridgeline_adapter(call_log=call_log, version=version))
    return reg
