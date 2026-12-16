"""Unified renderer adapter interface, Python/Pillow adapter, and safe host registry."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from PIL import Image, ImageDraw
from pydantic import Field

from .spec import Spec, _check_param_value

_ADAPTER_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


@dataclass(frozen=True)
class AdapterCapabilities:
    """Explicit adapter capability declaration used for planning, caching and safety checks."""

    kind: Literal["pillow", "external"]
    status: Literal["implemented", "interface_reserved"]
    supports_local_execution: bool
    supports_external_handoff: bool = True
    supports_fractional_source: bool = False
    deterministic: bool = True
    declared_dependencies_complete: bool = True
    bind_output_frame: bool = False
    output_context_complete: bool = True
    output_mode: Literal["RGB"] = "RGB"

    def to_dict(self) -> dict[str, Any]:
        return dict(
            kind=self.kind,
            status=self.status,
            supports_local_execution=self.supports_local_execution,
            supports_external_handoff=self.supports_external_handoff,
            supports_fractional_source=self.supports_fractional_source,
            deterministic=self.deterministic,
            declared_dependencies_complete=self.declared_dependencies_complete,
            bind_output_frame=self.bind_output_frame,
            output_context_complete=self.output_context_complete,
            output_mode=self.output_mode,
        )


@dataclass(frozen=True)
class FrameRenderRequest:
    """Immutable render context for a single authorized output frame."""

    frame: int
    time_q: str
    end_q: str
    pts: int
    time_base: str
    shot_id: str
    local_frame: int
    source_label: str
    source_q: str
    source_frame: int | None
    step_q: str
    width: int
    height: int
    scene: str | None
    params: dict[str, Any]
    output_context: dict[str, Any]
    dependencies: tuple[tuple[str, Path, str], ...]


class RendererAdapter(ABC):
    """Base contract for local and external shot renderers. Never invokes arbitrary shell strings."""

    id: str
    version: str
    description: str
    capabilities: AdapterCapabilities
    sources: tuple[str, ...] | None
    param_model: type[Spec] | None

    def __init__(
        self,
        *,
        id: str,
        version: str,
        capabilities: AdapterCapabilities,
        description: str = "",
        param_model: type[Spec] | None = None,
        sources: tuple[str, ...] | None = None,
    ):
        if not isinstance(id, str) or not _ADAPTER_ID.fullmatch(id):
            raise ValueError("Invalid renderer adapter ID")
        if not isinstance(version, str) or not version.strip() or len(version) > 64:
            raise ValueError("Invalid renderer adapter version")
        if param_model is not None and (
            not isinstance(param_model, type) or not issubclass(param_model, Spec)
        ):
            raise ValueError("param_model must be a vibefilm.spec.Spec subclass")
        self.id = id
        self.version = version.strip()
        self.capabilities = capabilities
        self.description = description[:240]
        self.param_model = param_model
        self.sources = tuple(sources) if sources is not None else None

    def validate_params(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("Render params must be a JSON object")
        if self.param_model is not None:
            return self.param_model.model_validate(params).model_dump()
        clean = {}
        for k in sorted(params):
            if not isinstance(k, str) or not _ADAPTER_ID.fullmatch(k):
                raise ValueError(f"Invalid render parameter key: {k!r}")
            _check_param_value(params[k])
            clean[k] = params[k]
        return clean

    def check_source(self, source_label: str) -> None:
        if self.sources is not None and source_label not in self.sources:
            raise ValueError(
                f"Adapter {self.id!r} only accepts source labels {list(self.sources)}, got {source_label!r}"
            )

    def describe(self) -> dict[str, Any]:
        return dict(
            id=self.id,
            version=self.version,
            kind=self.capabilities.kind,
            status=self.capabilities.status,
            description=self.description,
            sources=list(self.sources) if self.sources is not None else None,
            capabilities=self.capabilities.to_dict(),
            param_schema=self.param_model.model_json_schema() if self.param_model else None,
        )

    @abstractmethod
    def render_frame(self, request: FrameRenderRequest) -> Image.Image:
        """Render a single RGB PIL Image matching request.width x request.height."""


class PillowAdapter(RendererAdapter):
    """Concrete local Python/Pillow renderer adapter registered by trusted host code."""

    def __init__(
        self,
        *,
        id: str,
        version: str,
        draw: Callable[[FrameRenderRequest], Image.Image],
        description: str = "",
        param_model: type[Spec] | None = None,
        sources: tuple[str, ...] | None = None,
        deterministic: bool = True,
        declared_dependencies_complete: bool = True,
        supports_fractional_source: bool = False,
        bind_output_frame: bool = False,
        output_context_complete: bool = True,
    ):
        if not callable(draw):
            raise ValueError("PillowAdapter requires a callable draw function")
        super().__init__(
            id=id,
            version=version,
            description=description or "Local Python/Pillow frame renderer",
            param_model=param_model,
            sources=sources,
            capabilities=AdapterCapabilities(
                kind="pillow",
                status="implemented",
                supports_local_execution=True,
                supports_external_handoff=True,
                supports_fractional_source=supports_fractional_source,
                deterministic=deterministic,
                declared_dependencies_complete=declared_dependencies_complete,
                bind_output_frame=bind_output_frame,
                output_context_complete=output_context_complete,
                output_mode="RGB",
            ),
        )
        self._draw = draw

    def render_frame(self, request: FrameRenderRequest) -> Image.Image:
        image = self._draw(request)
        if not isinstance(image, Image.Image):
            raise ValueError(f"Adapter {self.id!r} did not return a PIL.Image.Image")
        if (
            image.mode != "RGB"
            or image.size != (request.width, request.height)
            or getattr(image, "is_animated", False)
        ):
            raise ValueError(
                f"Adapter {self.id!r} returned {image.mode} {image.size}, expected RGB "
                f"{(request.width, request.height)}"
            )
        return image.copy()


class ExternalManifestAdapter(RendererAdapter):
    """Standardized manifest export and validated PNG ingest bridge for external renderers."""

    def __init__(
        self,
        *,
        id: str,
        version: str,
        status: Literal["implemented", "interface_reserved"],
        description: str = "",
        param_model: type[Spec] | None = None,
        sources: tuple[str, ...] | None = None,
        supports_fractional_source: bool = False,
        deterministic: bool = True,
        declared_dependencies_complete: bool = True,
        bind_output_frame: bool = False,
        output_context_complete: bool = True,
    ):
        super().__init__(
            id=id,
            version=version,
            description=description,
            param_model=param_model,
            sources=sources,
            capabilities=AdapterCapabilities(
                kind="external",
                status=status,
                supports_local_execution=False,
                supports_external_handoff=True,
                supports_fractional_source=supports_fractional_source,
                deterministic=deterministic,
                declared_dependencies_complete=declared_dependencies_complete,
                bind_output_frame=bind_output_frame,
                output_context_complete=output_context_complete,
                output_mode="RGB",
            ),
        )

    def render_frame(self, request: FrameRenderRequest) -> Image.Image:
        raise ValueError(
            f"Adapter {self.id!r} ({self.capabilities.status}) does not execute locally; "
            "export a render manifest and ingest validated PNG frames instead"
        )


class SlateParams(Spec):
    """Typed parameters for the built-in declarative Python/Pillow reference adapter."""

    background: str = Field(default="#182230", pattern=r"^#[0-9a-fA-F]{6}$")
    accent: str = Field(default="#c7ee93", pattern=r"^#[0-9a-fA-F]{6}$")
    marker: str = Field(default="#ff7b54", pattern=r"^#[0-9a-fA-F]{6}$")
    grid: bool = True
    speed: float = Field(default=6.0, ge=0.0, le=200.0)
    bar_height: int = Field(default=28, ge=4, le=200)


class BlenderReservedParams(Spec):
    """Reserved interface contract for Blender external manifest handoff (no local Blender exec)."""

    scene_name: str = Field(default="Scene", min_length=1, max_length=120)
    view_layer: str = Field(default="ViewLayer", min_length=1, max_length=120)
    camera: str | None = Field(default=None, min_length=1, max_length=120)
    engine: Literal["CYCLES", "BLENDER_EEVEE", "BLENDER_WORKBENCH"] = "CYCLES"
    samples: int = Field(default=64, ge=1, le=16384)


class RemotionReservedParams(Spec):
    """Reserved interface contract for Remotion external manifest handoff (no local Node exec)."""

    composition: str = Field(default="Main", min_length=1, max_length=120)
    scale: float = Field(default=1.0, gt=0.0, le=4.0)
    image_format: Literal["png"] = "png"


def _draw_pillow_slate(req: FrameRenderRequest) -> Image.Image:
    p = req.params
    w, h = req.width, req.height
    im = Image.new("RGB", (w, h), p["background"])
    d = ImageDraw.Draw(im)
    if p["grid"]:
        step = max(24, min(w, h) // 8)
        for x in range(step, w, step):
            d.line((x, 0, x, h), fill="#263244", width=1)
        for y in range(step, h, step):
            d.line((0, y, w, y), fill="#263244", width=1)
    bar_h = min(p["bar_height"], max(4, h // 4))
    d.rectangle((0, h - bar_h, w, h), fill=p["accent"])
    src = req.source_frame if req.source_frame is not None else req.local_frame
    radius = max(10, min(w, h) // 10)
    cx = radius + int(round(src * p["speed"])) % max(1, w - 2 * radius)
    cy = h // 2
    d.ellipse(
        (cx - radius, cy - radius, cx + radius, cy + radius),
        fill=p["marker"],
        outline="#f1f4f6",
        width=2,
    )
    d.line((cx - radius, cy, cx + radius, cy), fill="#101316", width=2)
    d.line((cx, cy - radius, cx, cy + radius), fill="#101316", width=2)
    return im


class RendererRegistry:
    """Explicit host-owned registry of fixed renderer adapters. No dynamic module loading."""

    def __init__(self, adapters: list[RendererAdapter] | None = None):
        self._adapters: dict[str, RendererAdapter] = {}
        for adapter in adapters or []:
            self.register(adapter)

    def register(self, adapter: RendererAdapter, *, replace: bool = False) -> RendererRegistry:
        if not isinstance(adapter, RendererAdapter):
            raise ValueError("Expected a RendererAdapter instance")
        if adapter.id in self._adapters and not replace:
            raise ValueError(f"Renderer adapter {adapter.id!r} is already registered")
        self._adapters[adapter.id] = adapter
        return self

    def get(self, adapter_id: str) -> RendererAdapter | None:
        return self._adapters.get(adapter_id)

    def list(self) -> list[dict[str, Any]]:
        return [self._adapters[k].describe() for k in sorted(self._adapters)]

    def copy(self) -> RendererRegistry:
        return RendererRegistry(list(self._adapters.values()))


def default_registry() -> RendererRegistry:
    """Return a clean registry with built-in Pillow slate, generic external bridge, and reserved specs."""
    return RendererRegistry(
        [
            PillowAdapter(
                id="pillow-slate",
                version="1.0.0",
                draw=_draw_pillow_slate,
                param_model=SlateParams,
                description="Built-in deterministic Python/Pillow parametric slate renderer",
            ),
            ExternalManifestAdapter(
                id="external-manifest",
                version="1.0.0",
                status="implemented",
                description="Generic external renderer manifest export and validated PNG ingest bridge",
            ),
            ExternalManifestAdapter(
                id="blender",
                version="0.1.0-reserved",
                status="interface_reserved",
                param_model=BlenderReservedParams,
                description="Interface reserved for Blender external render manifest handoff (no local execution)",
            ),
            ExternalManifestAdapter(
                id="remotion",
                version="0.1.0-reserved",
                status="interface_reserved",
                param_model=RemotionReservedParams,
                description="Interface reserved for Remotion external render manifest handoff (no local execution)",
            ),
        ]
    )
