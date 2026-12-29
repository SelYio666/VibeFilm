"""Shot-level render planning, content-addressed frame cache, and atomic validated ingest."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

import av
import PIL
from PIL import Image

from . import __version__
from .audit import shot_at
from .media import digest, fingerprint, folder, read_json, write_json
from .renderers import FrameRenderRequest, RendererRegistry, default_registry
from .spec import (
    Project,
    RenderBudget,
    RenderManifest,
    RenderManifestTask,
    RenderOutputRules,
    RenderRequest,
    Repair,
    ShotRender,
)

CACHE_SCHEMA = 2
MAX_PNG_BYTES = 32_000_000
MAX_DEP_BYTES = 16_000_000
_HEX24 = re.compile(r"^[0-9a-f]{24}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_EXEC_ID = re.compile(r"^exec-[0-9]{4,20}-[0-9a-f]{8}$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def check_live_project(w) -> None:
    """A historical set can be approved, but today's approval still pins the live project."""
    current = Project.model_validate(read_json(w.project))
    if current.model_dump(exclude_unset=True) != w.config.model_dump(exclude_unset=True):
        raise ValueError("Project changed during execution; inspect inputs and plan again")


def _render_config_digest(w) -> str | None:
    return digest(w.config.render.model_dump()) if w.config.render is not None else None


@contextmanager
def exclusive_lock(lock_path: Path, message: str = "This render plan already has an active writer"):
    """Non-blocking cross-platform local file lock released automatically on exit or crash."""
    if lock_path.is_symlink():
        raise ValueError("Refusing linked render lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as f:
        if f.tell() == 0:
            f.write(b"\0")
            f.flush()
        f.seek(0)
        locked = False
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as e:
            raise ValueError(message) from e
        try:
            yield
        finally:
            if locked:
                try:
                    f.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(f, fcntl.LOCK_UN)
                except OSError:
                    pass


def _no_symlink_chain(root: Path, path: Path) -> None:
    cur = root
    rel = path.relative_to(root)
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Refusing symlink path component: {rel.as_posix()}")


def _resolve_project_file(w, relative: str, memo: dict | None = None) -> tuple[str, Path, str]:
    part = Path(relative)
    if (
        not relative
        or part.is_absolute()
        or part.drive
        or part.root
        or ".." in part.parts
        or ":" in relative
        or "\\" in relative
    ):
        raise ValueError(f"Dependency must be a project-relative path using /: {relative!r}")
    candidate = w.root / part
    if not candidate.exists() and not candidate.is_symlink():
        raise ValueError(f"Missing render dependency: {relative}")
    _no_symlink_chain(w.root, candidate)
    resolved = candidate.resolve()
    if resolved != candidate or not resolved.is_relative_to(w.root):
        raise ValueError(f"Dependency escapes project directory: {relative}")
    if resolved.is_relative_to(w.workspace):
        raise ValueError(f"Dependency cannot live inside .vibefilm: {relative}")
    if not resolved.is_file():
        raise ValueError(f"Dependency is not a regular file: {relative}")
    if resolved.stat().st_size > MAX_DEP_BYTES:
        raise ValueError(f"Dependency exceeds {MAX_DEP_BYTES} bytes: {relative}")
    return part.as_posix(), resolved, _hash_once(resolved, memo)


def _resolve_project_dir(w, relative: str) -> Path:
    if not relative or ":" in relative or "\\" in relative or ".." in Path(relative).parts:
        raise ValueError("Source directory must be a project-relative path using /")
    part = Path(relative)
    if part.is_absolute() or part.drive or part.root or part.anchor:
        raise ValueError("Source directory must be project-relative")
    candidate = w.root / part
    if not candidate.exists() and not candidate.is_symlink():
        raise ValueError(f"Missing render ingest directory: {relative}")
    _no_symlink_chain(w.root, candidate)
    resolved = candidate.resolve()
    if resolved != candidate or not resolved.is_dir() or resolved == w.root:
        raise ValueError("Use a real subdirectory inside the project, outside .vibefilm")
    if resolved.is_relative_to(w.workspace):
        raise ValueError("Render ingest directory must be outside .vibefilm")
    return resolved


def validate_png_bytes(raw: bytes, width: int, height: int, label: str = "frame"):
    """Return (None, png_sha256, rgb24_sha256). No caller keeps the decoded image, so none is copied."""
    if len(raw) > MAX_PNG_BYTES:
        raise ValueError(f"{label}: PNG exceeds {MAX_PNG_BYTES} bytes")
    try:
        with Image.open(BytesIO(raw), formats=["PNG"]) as im:
            im.load()
            if im.mode != "RGB" or im.size != (width, height) or getattr(im, "is_animated", False):
                raise ValueError(
                    f"{label}: expected single RGB PNG {(width, height)}, got {im.mode} {im.size}"
                )
            rgb_sha = hashlib.sha256(im.tobytes()).hexdigest()
            return None, hashlib.sha256(raw).hexdigest(), rgb_sha
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"{label}: invalid PNG image ({e})") from e


def encode_png_bytes(image: Image.Image, width: int, height: int, label: str = "frame"):
    if image.mode != "RGB" or image.size != (width, height) or getattr(image, "is_animated", False):
        raise ValueError(f"{label}: expected RGB image {(width, height)}, got {image.mode} {image.size}")
    buf = BytesIO()
    image.save(buf, format="PNG")
    raw = buf.getvalue()
    _, png_sha, pixel_sha = validate_png_bytes(raw, width, height, label)
    return raw, png_sha, pixel_sha


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except Exception:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def coerce_request(obj, *, repair_cache: bool | None = None) -> RenderRequest:
    if isinstance(obj, RenderRequest):
        req = obj
    elif isinstance(obj, Repair):
        req = RenderRequest(version=1, ticket=obj)
    elif isinstance(obj, dict) and "ticket" not in obj and "targets" in obj:
        req = RenderRequest(version=1, ticket=Repair.model_validate(obj))
    else:
        req = RenderRequest.model_validate(obj)
    if repair_cache is not None and repair_cache != req.repair_cache:
        req = req.model_copy(update={"repair_cache": repair_cache})
    return req


def _cache_entry_dir(w, cache_key: str) -> Path:
    return w.workspace / "render_cache" / cache_key[:2] / cache_key


def inspect_cache_entry(
    w,
    cache_key: str,
    *,
    width: int,
    height: int,
    adapter_id: str,
    adapter_version: str,
    provenance: str = "local",
):
    """Read-only cache integrity check. Verifies provenance, schema, metadata checksum, PNG and RGB24."""
    root = w.workspace / "render_cache"
    if not root.exists():
        return "miss", None, None, None
    if root.is_symlink() or root.resolve() != root:
        return "corrupt", None, None, "render_cache directory is a symlink"
    bucket = root / cache_key[:2]
    entry = bucket / cache_key
    if not bucket.exists():
        return "miss", None, None, None
    if bucket.is_symlink() or bucket.resolve() != bucket:
        return "corrupt", None, None, "cache bucket is a symlink"
    if not entry.exists() and not entry.is_symlink():
        return "miss", None, None, None
    if entry.is_symlink() or not entry.is_dir() or entry.resolve() != entry:
        return "corrupt", None, None, "cache entry is a symlink or non-directory"
    meta_path = entry / "meta.json"
    png_path = entry / "frame.png"
    if not meta_path.exists() and not png_path.exists():
        return "miss", None, None, None
    for label, p in (("meta.json", meta_path), ("frame.png", png_path)):
        if p.is_symlink() or not p.is_file():
            return "corrupt", None, None, f"missing or linked cache {label}"
    try:
        meta = read_json(meta_path, limit=1_000_000)
    except Exception as e:
        return "corrupt", None, None, f"unreadable cache meta.json ({e})"
    if not isinstance(meta, dict):
        return "corrupt", None, None, "cache meta.json is not an object"
    checksum = meta.get("checksum")
    body = {k: v for k, v in meta.items() if k != "checksum"}
    if not isinstance(checksum, str) or digest(body) != checksum:
        return "corrupt", None, None, "cache meta.json checksum mismatch"
    if (
        meta.get("version") != 1
        or meta.get("cache_schema") != CACHE_SCHEMA
        or meta.get("provenance") != provenance
        or meta.get("cache_key") != cache_key
        or meta.get("adapter") != adapter_id
        or meta.get("adapter_version") != adapter_version
        or meta.get("width") != width
        or meta.get("height") != height
        or meta.get("mode") != "RGB"
    ):
        return "corrupt", None, None, "cache metadata binding mismatch"
    try:
        raw = png_path.read_bytes()
        _, png_sha, pixel_sha = validate_png_bytes(raw, width, height, f"cache:{cache_key[:12]}")
    except Exception as e:
        return "corrupt", None, None, str(e)
    if png_sha != meta.get("png_sha256") or pixel_sha != meta.get("pixel_sha256"):
        return "corrupt", None, None, "cached PNG or RGB24 pixel digest mismatch"
    return "hit", meta, png_sha, None


def _quarantine_cache_entry(w, cache_key: str) -> str | None:
    entry = _cache_entry_dir(w, cache_key)
    if not entry.exists() and not entry.is_symlink():
        return None
    qroot = folder(folder(w.workspace, "render_cache"), ".quarantine")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = qroot / f"{cache_key[:16]}-{stamp}-{os.getpid()}-{time.time_ns() % 100000}"
    if entry.is_symlink():
        entry.unlink()
        return None
    entry.rename(dest)
    return dest.relative_to(w.root).as_posix()


def _commit_cache_entry(
    w,
    cache_key: str,
    raw_png: bytes,
    *,
    width: int,
    height: int,
    adapter_id: str,
    adapter_version: str,
    provenance: str,
    png_sha: str,
    pixel_sha: str,
    repair_cache: bool = False,
) -> tuple[str | None, bool]:
    """Atomically store a validated PNG + checksummed metadata into provenance-isolated render_cache."""
    cache_root = folder(w.workspace, "render_cache")
    locks = folder(cache_root, ".locks")
    lock_path = locks / f"{cache_key}.lock"
    with exclusive_lock(lock_path, f"Concurrent cache write for key {cache_key[:12]}"):
        status, _, _, reason = inspect_cache_entry(
            w,
            cache_key,
            width=width,
            height=height,
            adapter_id=adapter_id,
            adapter_version=adapter_version,
            provenance=provenance,
        )
        quarantined = None
        if status == "corrupt":
            if not repair_cache:
                raise ValueError(
                    f"Corrupt render cache detected ({reason}); pass repair_cache=True to rebuild"
                )
            quarantined = _quarantine_cache_entry(w, cache_key)
        bucket = folder(cache_root, cache_key[:2])
        entry = folder(bucket, cache_key)
        _, check_png, check_px = validate_png_bytes(raw_png, width, height, f"commit:{cache_key[:12]}")
        if check_png != png_sha or check_px != pixel_sha:
            raise ValueError("PNG digest mismatch during atomic cache commit")
        meta_body = dict(
            version=1,
            cache_schema=CACHE_SCHEMA,
            provenance=provenance,
            cache_key=cache_key,
            adapter=adapter_id,
            adapter_version=adapter_version,
            width=width,
            height=height,
            mode="RGB",
            size_bytes=len(raw_png),
            png_sha256=png_sha,
            pixel_sha256=pixel_sha,
            updated=_now(),
        )
        meta = meta_body | {"checksum": digest(meta_body)}
        _atomic_write_bytes(entry / "frame.png", raw_png)
        write_json(entry / "meta.json", meta)
        return quarantined, status == "corrupt"


def _frame_cache_key(
    *,
    provenance: str,
    adapter_id: str,
    adapter_version: str,
    adapter_kind: str,
    shot_id: str,
    source_label: str,
    scene: str | None,
    source_q: str,
    source_frame: int | None,
    step_q: str,
    width: int,
    height: int,
    params: dict,
    output_context: dict,
    dependencies: list[dict],
    bind_output_frame: bool,
    output_frame: int,
    local_frame: int,
    time_q: str,
    end_q: str,
    pts: int,
    time_base: str,
) -> str:
    payload = dict(
        cache_schema=CACHE_SCHEMA,
        provenance=provenance,
        engine=__version__,
        pillow=PIL.__version__,
        adapter=adapter_id,
        adapter_version=adapter_version,
        adapter_kind=adapter_kind,
        shot_id=shot_id,
        source_label=source_label,
        scene=scene,
        source_q=source_q,
        source_frame=source_frame,
        step_q=step_q,
        width=width,
        height=height,
        mode="RGB",
        params=params,
        output_context=output_context,
        dependencies=dependencies,
    )
    if bind_output_frame:
        payload.update(
            output_frame=output_frame,
            local_frame=local_frame,
            time_q=time_q,
            end_q=end_q,
            pts=pts,
            time_base=time_base,
        )
    return digest(payload)


def _shot_render_config(w, req: RenderRequest, shot_id: str) -> ShotRender | None:
    if shot_id in req.shots:
        return req.shots[shot_id]
    cfg = w.config.render
    if cfg is None:
        return None
    if shot_id in cfg.shots:
        return cfg.shots[shot_id]
    if cfg.default_adapter is not None:
        return ShotRender(adapter=cfg.default_adapter)
    return None


def _plan_internal(
    w, request, registry: RendererRegistry | None = None, *, repair_cache: bool | None = None
):
    req = coerce_request(request, repair_cache=repair_cache)
    reg = registry if registry is not None else getattr(w, "_renderers", None) or default_registry()
    contract = w.repair_plan(req.ticket)
    t = w.video
    width, height = t.info["width"], t.info["height"]
    frame_pixels = width * height
    proj_render = w.config.render
    max_frames = min(
        x
        for x in (
            w.config.limits.max_frames,
            proj_render.max_frames if proj_render else None,
            req.max_frames,
        )
        if x is not None
    )
    max_pixels = min(
        x
        for x in (
            w.config.limits.max_pixels,
            proj_render.max_pixels if proj_render else None,
            req.max_pixels,
        )
        if x is not None
    )
    requested_frames = contract["allowed_frames"]
    requested_pixels = requested_frames * frame_pixels

    hard_blockers: list[dict] = []
    local_blockers: list[dict] = []
    cache_blockers: list[dict] = []

    if requested_frames > max_frames:
        hard_blockers.append(
            dict(
                code="budget_exceeded",
                scope="plan",
                message=f"Target frame count ({requested_frames}) exceeds render max_frames ({max_frames})",
            )
        )
    if requested_pixels > max_pixels:
        hard_blockers.append(
            dict(
                code="budget_exceeded",
                scope="plan",
                message=f"Target pixels ({requested_pixels}) exceeds render max_pixels ({max_pixels})",
            )
        )

    proj_dep_entries: list[tuple[str, Path, str]] = []
    proj_dep_blockers: list[dict] = []
    dep_memo: dict = {}  # shots often share files; hash each once per plan
    if proj_render is not None:
        for rel in sorted(proj_render.dependencies):
            try:
                proj_dep_entries.append(_resolve_project_file(w, rel, dep_memo))
            except ValueError as e:
                code = "missing_dependency" if "Missing" in str(e) else "invalid_dependency"
                proj_dep_blockers.append(dict(code=code, scope="project", path=rel, message=str(e)))
    hard_blockers.extend(proj_dep_blockers)

    shot_cache: dict[str, dict] = {}
    shot_summaries: dict[str, dict] = {}
    tasks: list[dict] = []
    runtime_tasks: list[dict] = []
    corrupt_frames: list[dict] = []

    def prepare_shot(shot_id: str, source_label: str):
        if shot_id in shot_cache:
            return shot_cache[shot_id]
        s_blockers: list[dict] = []
        s_local_blockers: list[dict] = []
        sr = _shot_render_config(w, req, shot_id)
        adapter = None
        params = {}
        output_context = {}
        dep_entries = list(proj_dep_entries)
        deps_complete = False
        if sr is None:
            s_blockers.append(
                dict(
                    code="missing_shot_render",
                    scope="shot",
                    shot_id=shot_id,
                    message=f"Shot {shot_id!r} has no render adapter configuration",
                )
            )
        else:
            output_context = dict(sorted(sr.output_context.items()))
            adapter = reg.get(sr.adapter)
            if adapter is None:
                s_blockers.append(
                    dict(
                        code="unknown_adapter",
                        scope="shot",
                        shot_id=shot_id,
                        adapter=sr.adapter,
                        message=f"Renderer adapter {sr.adapter!r} is not registered in this host",
                    )
                )
            else:
                try:
                    adapter.check_source(source_label)
                except ValueError as e:
                    s_blockers.append(
                        dict(code="source_mismatch", scope="shot", shot_id=shot_id, message=str(e))
                    )
                try:
                    params = adapter.validate_params(sr.params)
                except Exception as e:
                    s_blockers.append(
                        dict(
                            code="invalid_params",
                            scope="shot",
                            shot_id=shot_id,
                            adapter=adapter.id,
                            message=f"Invalid params for {adapter.id!r}: {str(e)[:240]}",
                        )
                    )
                if not adapter.capabilities.supports_local_execution:
                    code = (
                        "reserved_adapter"
                        if adapter.capabilities.status == "interface_reserved"
                        else "external_adapter_only"
                    )
                    s_local_blockers.append(
                        dict(
                            code=code,
                            scope="local_execution",
                            shot_id=shot_id,
                            adapter=adapter.id,
                            message=(
                                f"Adapter {adapter.id!r} ({adapter.capabilities.status}) cannot execute locally; "
                                "use external render manifest handoff and validated PNG ingest"
                            ),
                        )
                    )
            seen_paths = {p for p, _, _ in dep_entries}
            for rel in sorted(sr.dependencies):
                if rel in seen_paths:
                    continue
                try:
                    item = _resolve_project_file(w, rel, dep_memo)
                    dep_entries.append(item)
                    seen_paths.add(item[0])
                except ValueError as e:
                    code = "missing_dependency" if "Missing" in str(e) else "invalid_dependency"
                    s_blockers.append(
                        dict(code=code, scope="shot", shot_id=shot_id, path=rel, message=str(e))
                    )
            dep_entries.sort(key=lambda x: x[0])
            deps_complete = bool(
                sr.dependencies_complete
                and (adapter is not None and adapter.capabilities.declared_dependencies_complete)
            )
        hard_blockers.extend(s_blockers)
        local_blockers.extend(s_local_blockers)
        info = dict(
            shot_render=sr,
            adapter=adapter,
            params=params,
            output_context=output_context,
            dep_entries=tuple(dep_entries),
            dep_hashes=[dict(path=p, sha256=s) for p, _, s in dep_entries],
            deps_complete=deps_complete,
            hard_blockers=s_blockers,
            local_blockers=s_local_blockers,
        )
        shot_cache[shot_id] = info
        return info

    for segment in contract["segments"]:
        seg_first = segment["first"]
        if seg_first is not None:
            sid = seg_first["id"]
            if sid not in shot_summaries:
                shot_summaries[sid] = dict(
                    shot_id=sid,
                    source_label=seg_first["source"],
                    adapter=None,
                    adapter_version=None,
                    adapter_kind=None,
                    adapter_status=None,
                    scene=None,
                    segments=[],
                    frames=[],
                    frame_count=0,
                    cache_hits=0,
                    to_render=0,
                    corrupt_cache_count=0,
                    uncacheable_count=0,
                    params={},
                    output_context={},
                    dependencies=[],
                    dependencies_complete=False,
                    blockers=[],
                )
            shot_summaries[sid]["segments"].append(
                dict(
                    start=segment["start"],
                    end=segment["end"],
                    source_start_q=segment["first"]["source_q"],
                    source_end_q=segment["last"]["source_q"],
                    step_q=segment["first"]["step_q"],
                )
            )

        for frame in range(segment["start"], segment["end"]):
            row = t.row(frame, w.config.defaults.sample_rate)
            s_info = shot_at(w.shots, frame)
            frame_blockers: list[dict] = []
            if s_info is None:
                b = dict(
                    code="unmapped_frame",
                    scope="frame",
                    frame=frame,
                    message=f"Frame #{frame} is in an unmapped timeline gap; refusing to guess source frame",
                )
                hard_blockers.append(b)
                frame_blockers.append(b)
                tasks.append(
                    dict(
                        frame=frame,
                        time=row["time"],
                        time_q=row["time_q"],
                        end_q=row["end_q"],
                        pts=row["pts"],
                        time_base=row["time_base"],
                        shot_id=None,
                        local_frame=None,
                        source_label=None,
                        source_q=None,
                        source_frame=None,
                        step_q=None,
                        width=width,
                        height=height,
                        pixels=frame_pixels,
                        adapter=None,
                        adapter_version=None,
                        adapter_kind=None,
                        adapter_status=None,
                        scene=None,
                        params={},
                        output_context={},
                        dependencies=[],
                        dependencies_complete=False,
                        cacheable=False,
                        cache_bypass_reason=None,
                        cache_key=None,
                        cache_status="blocked",
                        cached_sha256=None,
                        expected_file=f"{frame:08d}.png",
                        blockers=frame_blockers,
                    )
                )
                continue

            sid = s_info["id"]
            prepared = prepare_shot(sid, s_info["source"])
            sr = prepared["shot_render"]
            adapter = prepared["adapter"]
            summary = shot_summaries[sid]
            summary["frames"].append(frame)
            summary["frame_count"] += 1
            if sr is not None:
                summary["scene"] = sr.scene
                summary["output_context"] = prepared["output_context"]
                summary["dependencies"] = prepared["dep_hashes"]
                summary["dependencies_complete"] = prepared["deps_complete"]
            if adapter is not None:
                summary["adapter"] = adapter.id
                summary["adapter_version"] = adapter.version
                summary["adapter_kind"] = adapter.capabilities.kind
                summary["adapter_status"] = adapter.capabilities.status
                summary["params"] = prepared["params"]

            frame_blockers.extend(prepared["hard_blockers"])
            frame_blockers.extend(prepared["local_blockers"])

            if (
                s_info["source_frame"] is None
                and adapter is not None
                and not adapter.capabilities.supports_fractional_source
            ):
                b = dict(
                    code="fractional_source_frame",
                    scope="frame",
                    shot_id=sid,
                    frame=frame,
                    source_q=s_info["source_q"],
                    message=(
                        f"Frame #{frame} maps to fractional source position {s_info['source_q']}, "
                        f"unsupported by adapter {adapter.id!r}"
                    ),
                )
                hard_blockers.append(b)
                frame_blockers.append(b)

            has_hard = bool(
                prepared["hard_blockers"]
                or proj_dep_blockers
                or any(b["code"] == "fractional_source_frame" for b in frame_blockers)
            )
            cacheable = False
            cache_bypass_reason = None
            cache_key = None
            cache_status = "blocked"
            cached_sha = None
            provenance = None
            if not has_hard and adapter is not None and sr is not None:
                provenance = "local" if adapter.capabilities.kind == "pillow" else "external_ingest"
                if not prepared["deps_complete"]:
                    cache_bypass_reason = "incomplete_dependencies"
                    cache_status = "bypass_uncacheable"
                    summary["uncacheable_count"] += 1
                    summary["to_render"] += 1
                elif not adapter.capabilities.deterministic:
                    cache_bypass_reason = "nondeterministic_adapter"
                    cache_status = "bypass_uncacheable"
                    summary["uncacheable_count"] += 1
                    summary["to_render"] += 1
                elif not adapter.capabilities.output_context_complete:
                    cache_bypass_reason = "incomplete_output_context"
                    cache_status = "bypass_uncacheable"
                    summary["uncacheable_count"] += 1
                    summary["to_render"] += 1
                else:
                    cacheable = True
                    cache_key = _frame_cache_key(
                        provenance=provenance,
                        adapter_id=adapter.id,
                        adapter_version=adapter.version,
                        adapter_kind=adapter.capabilities.kind,
                        shot_id=sid,
                        source_label=s_info["source"],
                        scene=sr.scene,
                        source_q=s_info["source_q"],
                        source_frame=s_info["source_frame"],
                        step_q=s_info["step_q"],
                        width=width,
                        height=height,
                        params=prepared["params"],
                        output_context=prepared["output_context"],
                        dependencies=prepared["dep_hashes"],
                        bind_output_frame=adapter.capabilities.bind_output_frame,
                        output_frame=frame,
                        local_frame=s_info["local_frame"],
                        time_q=row["time_q"],
                        end_q=row["end_q"],
                        pts=row["pts"],
                        time_base=row["time_base"],
                    )
                    c_status, _, c_sha, c_reason = inspect_cache_entry(
                        w,
                        cache_key,
                        width=width,
                        height=height,
                        adapter_id=adapter.id,
                        adapter_version=adapter.version,
                        provenance=provenance,
                    )
                    cache_status = c_status
                    cached_sha = c_sha
                    if c_status == "hit":
                        summary["cache_hits"] += 1
                    elif c_status == "miss":
                        summary["to_render"] += 1
                    elif c_status == "corrupt":
                        summary["corrupt_cache_count"] += 1
                        summary["to_render"] += 1
                        corrupt_frames.append(
                            dict(frame=frame, shot_id=sid, cache_key=cache_key, reason=c_reason)
                        )
                        if not req.repair_cache:
                            cb = dict(
                                code="corrupt_cache",
                                scope="cache",
                                shot_id=sid,
                                frame=frame,
                                cache_key=cache_key,
                                message=(
                                    f"Corrupt cache entry for frame #{frame} ({c_reason}); "
                                    "inspect and pass --repair-cache to quarantine and rebuild"
                                ),
                            )
                            cache_blockers.append(cb)
                            frame_blockers.append(cb)

            task = dict(
                frame=frame,
                time=row["time"],
                time_q=row["time_q"],
                end_q=row["end_q"],
                pts=row["pts"],
                time_base=row["time_base"],
                shot_id=sid,
                local_frame=s_info["local_frame"],
                source_label=s_info["source"],
                source_q=s_info["source_q"],
                source_frame=s_info["source_frame"],
                step_q=s_info["step_q"],
                width=width,
                height=height,
                pixels=frame_pixels,
                adapter=adapter.id if adapter else (sr.adapter if sr else None),
                adapter_version=adapter.version if adapter else None,
                adapter_kind=adapter.capabilities.kind if adapter else None,
                adapter_status=adapter.capabilities.status if adapter else None,
                scene=sr.scene if sr else None,
                params=prepared["params"],
                output_context=prepared["output_context"],
                dependencies=prepared["dep_hashes"],
                dependencies_complete=prepared["deps_complete"],
                cacheable=cacheable,
                cache_bypass_reason=cache_bypass_reason,
                cache_key=cache_key,
                cache_status=cache_status,
                cached_sha256=cached_sha,
                expected_file=f"{frame:08d}.png",
                blockers=frame_blockers,
            )
            tasks.append(task)
            runtime_tasks.append(
                dict(
                    task=task,
                    adapter=adapter,
                    dep_entries=prepared["dep_entries"],
                    provenance=provenance,
                )
            )

    for sid, summary in shot_summaries.items():
        seen_msgs = set()
        merged = []
        for task in tasks:
            if task["shot_id"] == sid:
                for b in task["blockers"]:
                    sig = (b["code"], b.get("frame"), b["message"])
                    if sig not in seen_msgs:
                        seen_msgs.add(sig)
                        merged.append(b)
        summary["blockers"] = merged

    all_blockers = []
    seen_b = set()
    for b in [*hard_blockers, *cache_blockers, *local_blockers]:
        sig = (b["code"], b.get("shot_id"), b.get("frame"), b.get("path"), b["message"])
        if sig not in seen_b:
            seen_b.add(sig)
            all_blockers.append(b)

    cache_hit_frames = sum(1 for x in tasks if x["cache_status"] == "hit")
    corrupt_cache_frames = sum(1 for x in tasks if x["cache_status"] == "corrupt")
    bypass_cache_frames = sum(1 for x in tasks if x["cache_status"] == "bypass_uncacheable")
    render_frames = sum(
        1 for x in tasks if x["cache_status"] in ("miss", "corrupt", "bypass_uncacheable")
    )

    plan_identity = [
        "render-plan-v2",
        __version__,
        av.__version__,
        PIL.__version__,
        t.sha,
        w.timeline_digest,
        contract["plan_id"],
        width,
        height,
        max_frames,
        max_pixels,
        req.repair_cache,
        [
            dict(
                frame=x["frame"],
                local_frame=x["local_frame"],
                time_q=x["time_q"],
                end_q=x["end_q"],
                pts=x["pts"],
                time_base=x["time_base"],
                shot_id=x["shot_id"],
                source_q=x["source_q"],
                adapter=x["adapter"],
                adapter_version=x["adapter_version"],
                scene=x["scene"],
                params=x["params"],
                output_context=x["output_context"],
                dependencies=x["dependencies"],
                dependencies_complete=x["dependencies_complete"],
                cacheable=x["cacheable"],
                cache_key=x["cache_key"],
            )
            for x in tasks
        ],
    ]
    plan_id = digest(plan_identity)[:24]
    can_export_manifest = not hard_blockers
    can_execute = not hard_blockers and not cache_blockers and not local_blockers

    if can_execute:
        next_action = f"vibefilm render <request.json> --execute {plan_id} --allow-render"
    elif can_export_manifest and local_blockers and not cache_blockers:
        next_action = (
            f"vibefilm render-manifest <request.json>  # 外部渲染完成后再执行 "
            f"render-ingest --source <dir> --execute {plan_id} --allow-render"
        )
    elif cache_blockers and not hard_blockers:
        next_action = (
            "检查损坏缓存后重新规划并显式重建：vibefilm render-plan <request.json> --repair-cache"
        )
    else:
        next_action = "先解决 blockers 中的阻塞原因（如补齐镜头映射、渲染参数或依赖文件）后重新规划。"

    budget = dict(
        max_frames=max_frames,
        max_pixels=max_pixels,
        requested_frames=requested_frames,
        requested_pixels=requested_pixels,
        cache_hit_frames=cache_hit_frames,
        render_frames=render_frames,
        render_pixels=render_frames * frame_pixels,
        corrupt_cache_frames=corrupt_cache_frames,
        bypass_cache_frames=bypass_cache_frames,
    )
    output_validation = dict(
        format="PNG",
        mode="RGB",
        width=width,
        height=height,
        max_file_bytes=MAX_PNG_BYTES,
        expected_frame_count=requested_frames,
        exact_frames=[x["frame"] for x in tasks],
    )
    result = dict(
        version=1,
        engine=__version__,
        plan_id=plan_id,
        repair_plan_id=contract["plan_id"],
        source=t.sha,
        ticket=req.ticket.model_dump(),
        width=width,
        height=height,
        pixel_format="RGB",
        container_format="PNG",
        allowed_frames=requested_frames,
        protected_frames=contract["protected_frames"],
        protected_neighbors=contract["protected_neighbors"],
        fully_mapped=contract["fully_mapped"],
        repair_cache=req.repair_cache,
        can_execute=can_execute,
        can_export_manifest=can_export_manifest,
        requires_local_approval=True,
        budget=budget,
        output_validation=output_validation,
        shots=list(shot_summaries.values()),
        tasks=tasks,
        corrupt_frames=corrupt_frames,
        blockers=all_blockers,
        next_action=next_action,
    )
    return req, result, runtime_tasks


def plan(w, request, registry: RendererRegistry | None = None, *, repair_cache: bool | None = None):
    """Read-only shot-level and frame-level render plan. Never invokes renderers or writes revisions."""
    _, result, _ = _plan_internal(w, request, registry, repair_cache=repair_cache)
    return result


def build_manifest(plan_result: dict) -> dict:
    """Build a schema-validated standalone RenderManifest from a non-blocked render plan."""
    if not plan_result["can_export_manifest"]:
        reasons = "; ".join(b["message"] for b in plan_result["blockers"][:4])
        raise ValueError(f"Cannot build render manifest due to blockers: {reasons}")
    tasks = []
    for x in plan_result["tasks"]:
        tasks.append(
            RenderManifestTask(
                frame=x["frame"],
                time=x["time"],
                time_q=x["time_q"],
                end_q=x["end_q"],
                pts=x["pts"],
                time_base=x["time_base"],
                shot_id=x["shot_id"],
                local_frame=x["local_frame"],
                source_label=x["source_label"],
                source_q=x["source_q"],
                source_frame=x["source_frame"],
                step_q=x["step_q"],
                width=x["width"],
                height=x["height"],
                adapter=x["adapter"],
                adapter_version=x["adapter_version"],
                adapter_kind=x["adapter_kind"],
                adapter_status=x["adapter_status"],
                scene=x["scene"],
                params=x["params"],
                output_context=x["output_context"],
                dependencies=x["dependencies"],
                dependencies_complete=x["dependencies_complete"],
                cacheable=x["cacheable"],
                cache_key=x["cache_key"],
                cache_status=x["cache_status"],
                expected_file=x["expected_file"],
            ).model_dump()
        )
    execution = "local_or_external" if plan_result["can_execute"] else "external_handoff_only"
    body = dict(
        version=1,
        engine=plan_result["engine"],
        execution=execution,
        plan_id=plan_result["plan_id"],
        repair_plan_id=plan_result["repair_plan_id"],
        source=plan_result["source"],
        protected_frames=plan_result["protected_frames"],
        protected_neighbors=plan_result["protected_neighbors"],
        budget=RenderBudget.model_validate(plan_result["budget"]).model_dump(),
        output_validation=RenderOutputRules.model_validate(
            plan_result["output_validation"]
        ).model_dump(),
        tasks=tasks,
    )
    doc = body | {"checksum": digest(body)}
    RenderManifest.model_validate(doc)
    return doc


def export_manifest(
    w, request, registry: RendererRegistry | None = None, *, repair_cache: bool | None = None
):
    """Non-executing handoff: write a standalone RenderManifest JSON under .vibefilm/renders/manifests/."""
    _, plan_result, _ = _plan_internal(w, request, registry, repair_cache=repair_cache)
    manifest = build_manifest(plan_result)
    root = folder(folder(w.workspace, "renders"), "manifests")
    dest = folder(root, plan_result["plan_id"])
    path = dest / "render_manifest.json"
    write_json(path, manifest)
    return dict(
        plan_id=plan_result["plan_id"],
        repair_plan_id=plan_result["repair_plan_id"],
        execution=manifest["execution"],
        checksum=manifest["checksum"],
        manifest=manifest,
        artifacts={"render_manifest.json": path.relative_to(w.root).as_posix()},
    )


def _save_run_state(path: Path, state: dict) -> None:
    state["updated"] = _now()
    write_json(path, dict(state=state, checksum=digest(state)))


def _load_run_state(path: Path) -> dict | None:
    if path.is_symlink():
        raise ValueError("Refusing linked render state")
    if not path.exists():
        return None
    packet = read_json(path)
    if (
        not isinstance(packet, dict)
        or not isinstance(packet.get("state"), dict)
        or digest(packet["state"]) != packet.get("checksum")
    ):
        raise ValueError("Damaged render state; inspect the run folder before retrying")
    return packet["state"]


def _read_verified_receipt(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or linked render receipt")
    raw = read_json(path)
    if not isinstance(raw, dict):
        raise ValueError("Damaged render receipt")
    chk = raw.get("checksum")
    body = {k: v for k, v in raw.items() if k != "checksum"}
    if not isinstance(chk, str) or digest(body) != chk:
        raise ValueError("Damaged render receipt checksum")
    return raw


def _collect_plan_dependencies(runtime_tasks: list[dict]) -> list[dict]:
    by_path: dict[str, str] = {}
    for rt in runtime_tasks:
        for rel, _, sha in rt["dep_entries"]:
            by_path[rel] = sha
    return [dict(path=p, sha256=by_path[p]) for p in sorted(by_path)]


def _file_stamp(path: Path) -> tuple:
    st = path.stat()
    return (st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns)


def _hash_once(path: Path, memo: dict | None) -> str:
    """Full SHA-256, skipped when memo holds a hash taken under the same stat (as video.unchanged())."""
    stamp = _file_stamp(path)
    if memo is not None and memo.get(path, (None,))[0] == stamp:
        return memo[path][1]
    sha = fingerprint(path)
    if memo is not None and _file_stamp(path) == stamp:
        memo[path] = (stamp, sha)
    return sha


def _verify_files(entries, memo: dict | None = None) -> None:
    """Without memo every file is fully re-hashed; with memo only files whose stat changed are."""
    checked = {}
    for rel, path, expected_sha in entries:
        if path not in checked:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_DEP_BYTES:
                raise ValueError(f"Render dependency changed during execution: {rel}")
            checked[path] = _hash_once(path, memo)
        if checked[path] != expected_sha:
            raise ValueError(f"Render dependency changed during execution: {rel}")


def _verify_deps_unchanged(runtime_tasks: list[dict], memo: dict | None = None) -> None:
    _verify_files((entry for rt in runtime_tasks for entry in rt["dep_entries"]), memo)


def _stage_png(frame_dir: Path, n: int, raw: bytes) -> Path:
    """Keep validated frames on disk until publish instead of holding every PNG in memory."""
    path = frame_dir / f"{n:08d}.png"
    path.write_bytes(raw)
    return path


def _payload_bytes(payload: dict) -> bytes:
    return payload["raw"] if "raw" in payload else payload["path"].read_bytes()


def _snapshot_dependencies(
    runtime_tasks: list[dict], snap_root: Path
) -> dict[str, tuple[str, Path, str]]:
    """Copy verified dependency files into a run-local immutable snapshot directory."""
    snaps: dict[str, tuple[str, Path, str]] = {}
    idx = 0
    for rt in runtime_tasks:
        for rel, path, expected_sha in rt["dep_entries"]:
            if rel in snaps:
                continue
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Render dependency changed during execution: {rel}")
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != expected_sha:
                raise ValueError(f"Render dependency changed during execution: {rel}")
            safe_name = f"dep-{idx:04d}-{Path(rel).name}"
            snap_path = snap_root / safe_name
            _atomic_write_bytes(snap_path, data)
            if fingerprint(snap_path) != expected_sha:
                raise ValueError(f"Dependency snapshot checksum mismatch: {rel}")
            snaps[rel] = (rel, snap_path, expected_sha)
            idx += 1
    return snaps


def _init_shot_counters(plan_result: dict, *, include_ingested: bool = False) -> dict[str, dict]:
    out = {}
    for s in plan_result["shots"]:
        row = dict(
            shot_id=s["shot_id"],
            adapter=s["adapter"],
            adapter_version=s["adapter_version"],
            total_frames=s["frame_count"],
            cache_hits=0,
            rendered=0,
            corrupt_recovered=0,
            bypass_cache=0,
            failed=0,
        )
        if include_ingested:
            row["ingested"] = 0
        out[s["shot_id"]] = row
    return out


def _new_execution_dir(run_dir: Path, plan_id: str, attempts: int, mode: str) -> tuple[str, Path]:
    exec_root = folder(run_dir, "executions")
    exec_id = f"exec-{attempts:04d}-{digest([plan_id, attempts, mode, time.time_ns()])[:8]}"
    exec_dir = folder(exec_root, exec_id)
    return exec_id, exec_dir


def _has_publication_record(w, manifest: dict) -> bool:
    """Missing evidence of a recorded commit is damage, not permission to adopt."""
    state = _publication_state(w, manifest)
    sid = manifest["artifact_set_id"]
    version = manifest.get("version")
    if version not in (1, 2):
        raise ValueError("Unsupported render_set publication record")
    ledger = state.get("published_sets")
    if not isinstance(ledger, dict):
        if version != 1 or "published_sets" in state:
            raise ValueError("Damaged render_set publication ledger")
        ledger = {}  # Legacy v1 only proves its last completed set.
    if sid in ledger or sid in (
        state.get("last_completed_artifact_set_id"),
        state.get("artifact_set_id"),
    ):
        _committed_receipt(w, manifest)  # Propagate damaged/missing evidence; never repoint.
        return True
    return False


def _reuse_or_adopt_set(w, dest: Path, existing: dict, proposed: dict) -> dict:
    """Called under the new plan's lock, after all frame hashes have matched."""
    if _has_publication_record(w, existing):
        return existing
    cur = _publication_state(w, proposed)
    ledger = cur.get("published_sets")
    sid = proposed["artifact_set_id"]
    if (
        not isinstance(ledger, dict)
        or sid in ledger
        or cur.get("status") != "running"
        or cur.get("latest_execution_id") != proposed["render_execution_id"]
    ):
        raise ValueError("Conflicting render_set publication state; inspect the run before retrying")
    owner = existing["render_plan_id"]
    lock = w.workspace / "renders" / "runs" / owner / "run.lock"
    with nullcontext() if owner == proposed["render_plan_id"] else exclusive_lock(lock):
        latest, _ = _read_set_manifest(w, sid)
        if latest != existing:
            # A third writer may now hold a different lock. Never mutate under a stale lock.
            raise ValueError("Render set owner or manifest changed; inspect status and retry")
        if _has_publication_record(w, latest):
            return latest
        write_json(dest / "manifest.json", proposed)
        return proposed


def _publish_artifact_set(
    w,
    plan_result: dict,
    frame_payloads: dict[int, dict],
    *,
    provenance: str,
    execution_id: str,
    plan_dependencies: list[dict],
) -> tuple[str, dict, str, bool]:
    """Atomically publish an immutable, hash-bound artifact set containing ONLY authorized frames."""
    expected_frames = [t["frame"] for t in plan_result["tasks"]]
    if sorted(frame_payloads) != expected_frames:
        raise ValueError("Rendered frame set does not match exact authorized targets")

    check_live_project(w)
    cfg_digest = _render_config_digest(w)
    set_identity = [
        "render-set-v2",
        provenance,
        plan_result["source"],
        plan_result["repair_plan_id"],
        plan_result["width"],
        plan_result["height"],
        plan_dependencies,
        cfg_digest,
        [
            (
                n,
                frame_payloads[n]["png_sha256"],
                frame_payloads[n]["pixel_sha256"],
                frame_payloads[n]["cache_key"],
            )
            for n in expected_frames
        ],
    ]
    set_id = digest(set_identity)[:24]
    sets_root = folder(folder(w.workspace, "renders"), "sets")
    dest = sets_root / set_id
    manifest_frames = {
        str(n): dict(
            file=f"{n:08d}.png",
            sha256=frame_payloads[n]["png_sha256"],
            pixel_sha256=frame_payloads[n]["pixel_sha256"],
            cache_key=frame_payloads[n]["cache_key"],
            shot_id=frame_payloads[n]["shot_id"],
            source_q=frame_payloads[n]["source_q"],
            adapter=frame_payloads[n]["adapter"],
            adapter_version=frame_payloads[n]["adapter_version"],
            origin=frame_payloads[n]["origin"],
        )
        for n in expected_frames
    }
    manifest_body = dict(
        version=2,
        engine=__version__,
        provenance=provenance,
        artifact_set_id=set_id,
        render_plan_id=plan_result["plan_id"],
        render_execution_id=execution_id,
        repair_plan_id=plan_result["repair_plan_id"],
        source=plan_result["source"],
        width=plan_result["width"],
        height=plan_result["height"],
        mode="RGB",
        dependencies=plan_dependencies,
        render_config_digest=cfg_digest,
        frames=manifest_frames,
    )
    manifest = manifest_body | {"checksum": digest(manifest_body)}

    created_new_set = False
    if dest.exists() or dest.is_symlink():
        verified_hashes, _, _, existing = _verify_set_files(
            w, set_id, w.repair_plan(plan_result["ticket"])
        )
        if any(verified_hashes[n] != frame_payloads[n]["png_sha256"] for n in expected_frames):
            raise ValueError("Existing render artifact set disagrees with newly verified hashes")
        manifest = _reuse_or_adopt_set(w, dest, existing, manifest)
    else:
        with TemporaryDirectory(dir=sets_root, prefix=".staging-") as staging:
            tmp = Path(staging) / "set"
            tmp.mkdir()
            for n in expected_frames:
                raw = _payload_bytes(frame_payloads[n])
                _, p_sha, px_sha = validate_png_bytes(
                    raw, plan_result["width"], plan_result["height"], f"publish:#{n}"
                )
                if (
                    p_sha != frame_payloads[n]["png_sha256"]
                    or px_sha != frame_payloads[n]["pixel_sha256"]
                ):
                    raise ValueError(f"Frame #{n} failed final verification before artifact set publish")
                _atomic_write_bytes(tmp / f"{n:08d}.png", raw)
            write_json(tmp / "manifest.json", manifest)
            check_live_project(w)
            for dep in plan_dependencies:
                if _resolve_project_file(w, dep["path"])[2] != dep["sha256"]:
                    raise ValueError(f"Render dependency changed during execution: {dep['path']}")
            try:
                tmp.rename(dest)
                created_new_set = True
            except OSError:
                if not (dest.exists() or dest.is_symlink()):
                    raise
                verified_hashes, _, _ = load_artifact_set(
                    w, set_id, w.repair_plan(plan_result["ticket"])
                )
                if any(verified_hashes[n] != frame_payloads[n]["png_sha256"] for n in expected_frames):
                    raise ValueError("Concurrent render artifact set conflict")
    return set_id, manifest, (dest / "manifest.json").relative_to(w.root).as_posix(), created_new_set


def load_artifact_set(
    w, set_id: str, contract: dict, *, allow_stale: bool = False
) -> tuple[dict[int, str], Path, list[dict]]:
    """Require both verified pixels and a completed publication, even for stale opt-in."""
    hashes, dest, deps, manifest = _verify_set_files(w, set_id, contract, allow_stale=allow_stale)
    _committed_receipt(w, manifest)
    return hashes, dest, deps


def _publication_state(w, manifest: dict) -> dict:
    plan_id = manifest.get("render_plan_id")
    if not isinstance(plan_id, str) or not _HEX24.fullmatch(plan_id):
        raise ValueError("Invalid render_set plan")
    path = w.workspace / "renders" / "runs" / plan_id / "state.json"
    _no_symlink_chain(w.workspace, path)
    state = _load_run_state(path)
    if not state or state.get("plan_id") != plan_id:
        raise ValueError("Missing render_set publication state")
    return state


def _seed_published_sets(w, prior: dict | None) -> dict[str, str]:
    """Carry forward ledger entries, migrating only a provably committed legacy v1 tail set."""
    if not prior:
        return {}
    ledger = prior.get("published_sets")
    if isinstance(ledger, dict):
        return dict(ledger)
    sid = prior.get("last_completed_artifact_set_id")
    if not isinstance(sid, str) or not _HEX24.fullmatch(sid):
        return {}
    try:
        manifest, _ = _read_set_manifest(w, sid)
        if manifest.get("render_plan_id") != prior.get("plan_id"):
            return {}
        rec = _committed_receipt(w, manifest)
        eid = rec.get("execution_id")
        if isinstance(eid, str) and eid:
            return {sid: eid}
    except (ValueError, OSError):
        pass
    return {}


def _committed_receipt(w, manifest: dict) -> dict:
    state = _publication_state(w, manifest)
    sid = manifest["artifact_set_id"]
    eid = manifest.get("render_execution_id")
    plan_id = manifest["render_plan_id"]
    if manifest.get("version") == 2:
        ledger = state.get("published_sets")
        if not isinstance(ledger, dict) or ledger.get(sid) != eid or not eid:
            raise ValueError("Uncommitted render_set; inspect render status and retry")
    elif manifest.get("version") == 1:
        ledger = state.get("published_sets")
        if isinstance(ledger, dict):
            eid = eid or ledger.get(sid)
            if not eid or ledger.get(sid) != eid:
                raise ValueError("Legacy render_set has no verifiable commit; re-render")
        else:
            # Legacy runs have no commit ledger. Only the last known successful set
            # is provable from state; keep historical revision files separately readable.
            if state.get("last_completed_artifact_set_id") != sid:
                raise ValueError("Legacy render_set has no verifiable commit; re-render")
            eid = eid or state.get("last_completed_execution_id")
            if state.get("latest_execution_id") == eid and state.get("status") != "completed":
                raise ValueError("Interrupted legacy render_set")
    else:
        raise ValueError("Unsupported render_set publication record")
    rec = load_execution_receipt(w, plan_id, eid)
    if not rec or any(
        rec.get(k) != v
        for k, v in {
            "status": "completed",
            "execution_id": eid,
            "plan_id": plan_id,
            "artifact_set_id": sid,
            "source": manifest.get("source"),
            "repair_plan_id": manifest.get("repair_plan_id"),
        }.items()
    ):
        raise ValueError("Missing or mismatched committed render_set receipt")
    return rec


def published_set_receipt(w, set_id: str) -> dict:
    """Read commit metadata for the desk; patch separately validates PNGs and freshness."""
    manifest, _ = _read_set_manifest(w, set_id)
    return _committed_receipt(w, manifest)


def _read_set_manifest(w, set_id: str) -> tuple[dict, Path]:
    if not isinstance(set_id, str) or not _HEX24.fullmatch(set_id):
        raise ValueError("Invalid render_set ID")
    sets_root = w.workspace / "renders" / "sets"
    dest = sets_root / set_id
    if not dest.exists() and not dest.is_symlink():
        raise ValueError(f"Missing render_set {set_id}")
    _no_symlink_chain(w.workspace, dest)
    if dest.resolve() != dest or not dest.is_dir():
        raise ValueError("Invalid or linked render_set directory")
    manifest_path = dest / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("Missing or linked render_set manifest.json")
    manifest = read_json(manifest_path)
    if not isinstance(manifest, dict):
        raise ValueError("Damaged render_set manifest.json")
    checksum = manifest.get("checksum")
    body = {k: v for k, v in manifest.items() if k != "checksum"}
    if not isinstance(checksum, str) or digest(body) != checksum:
        raise ValueError("Damaged render_set manifest checksum")
    if manifest.get("artifact_set_id") != set_id:
        raise ValueError("render_set manifest ID mismatch")
    return manifest, dest


def _verify_set_files(w, set_id: str, contract: dict, *, allow_stale: bool = False):
    manifest, dest = _read_set_manifest(w, set_id)
    if manifest.get("source") != w.video.sha or manifest.get("repair_plan_id") != contract["plan_id"]:
        raise ValueError("render_set does not match current video or repair ticket")
    width, height = w.video.info["width"], w.video.info["height"]
    if (
        manifest.get("width") != width
        or manifest.get("height") != height
        or manifest.get("mode") != "RGB"
    ):
        raise ValueError("render_set dimensions or pixel mode mismatch")
    expected_frames = [
        n for span in contract["ticket"]["targets"] for n in range(span["start"], span["end"])
    ]
    manifest_frames = manifest.get("frames")
    if not isinstance(manifest_frames, dict):
        raise ValueError("Damaged render_set frame table")
    if sorted(int(k) for k in manifest_frames) != expected_frames:
        raise ValueError("render_set frame list does not match exact repair ticket targets")
    expected_files = {"manifest.json"} | {f"{n:08d}.png" for n in expected_frames}
    actual_entries = {p.name for p in dest.iterdir()}
    if actual_entries != expected_files:
        raise ValueError("render_set contains unexpected or missing files")

    # Verify freshness of declared render dependencies and project render configuration.
    declared_deps = manifest.get("dependencies", [])
    if not isinstance(declared_deps, list):
        raise ValueError("Damaged render_set dependency list")
    live_deps: list[dict] = []
    for dep in declared_deps:
        if (
            not isinstance(dep, dict)
            or not isinstance(dep.get("path"), str)
            or not isinstance(dep.get("sha256"), str)
        ):
            raise ValueError("Damaged render_set dependency entry")
        rel = dep["path"]
        expected_sha = dep["sha256"]
        try:
            norm_rel, _, live_sha = _resolve_project_file(w, rel)
        except ValueError as e:
            if not allow_stale:
                raise ValueError(
                    f"Render set {set_id} is stale: declared dependency unavailable ({rel}); "
                    "re-render and plan patch again"
                ) from e
            live_deps.append(dict(path=rel, sha256=None, expected_sha256=expected_sha))
            continue
        if live_sha != expected_sha and not allow_stale:
            raise ValueError(
                f"Render set {set_id} is stale: declared dependency changed ({norm_rel}); "
                "re-render and plan patch again"
            )
        live_deps.append(dict(path=norm_rel, sha256=live_sha))

    check_live_project(w)
    expected_cfg_digest = manifest.get("render_config_digest")
    current_cfg_digest = _render_config_digest(w)
    if (
        "render_config_digest" in manifest
        and current_cfg_digest != expected_cfg_digest
        and not allow_stale
    ):
        raise ValueError(
            f"Render set {set_id} is stale: project render configuration changed; "
            "re-render and plan patch again"
        )

    hashes: dict[int, str] = {}
    for n in expected_frames:
        meta = manifest_frames[str(n)]
        fname = f"{n:08d}.png"
        if meta.get("file") != fname:
            raise ValueError(f"render_set filename mismatch for frame #{n}")
        fpath = dest / fname
        if fpath.is_symlink() or not fpath.is_file():
            raise ValueError(f"Missing or linked PNG in render_set for frame #{n}")
        raw = fpath.read_bytes()
        _, png_sha, pixel_sha = validate_png_bytes(raw, width, height, f"render_set:#{n}")
        if png_sha != meta.get("sha256") or pixel_sha != meta.get("pixel_sha256"):
            raise ValueError(f"render_set PNG tampered or corrupted at frame #{n}")
        hashes[n] = png_sha
    return hashes, dest, live_deps, manifest


def _record_failed_attempt(
    w,
    *,
    run_dir: Path,
    state_path: Path,
    exec_id: str,
    exec_dir: Path,
    manifest_doc: dict,
    plan_result: dict,
    mode: str,
    attempts: int,
    prior: dict | None,
    completed_frames: list[int],
    rendered_frame_numbers: list[int],
    cached_frame_numbers: list[int],
    recovered_corrupt_frames: list[int],
    failed_frame: int | None,
    err: Exception,
    published_sets: dict[str, str],
) -> None:
    manifest_path = exec_dir / "render_manifest.json"
    receipt_path = exec_dir / "receipt.json"
    if not manifest_path.is_file():
        write_json(manifest_path, manifest_doc)
    err_info = dict(frame=failed_frame, type=type(err).__name__, message=str(err)[:400])
    failed_receipt = dict(
        version=1,
        engine=__version__,
        mode=mode,
        execution_id=exec_id,
        plan_id=plan_result["plan_id"],
        repair_plan_id=plan_result["repair_plan_id"],
        artifact_set_id=None,
        source=plan_result["source"],
        status="failed",
        attempts=attempts,
        updated=_now(),
        failed_frame=failed_frame,
        error=err_info,
        completed_frames=list(completed_frames),
        artifacts={
            "render_manifest.json": manifest_path.relative_to(w.root).as_posix(),
            "receipt.json": receipt_path.relative_to(w.root).as_posix(),
        },
    )
    failed_receipt["checksum"] = digest(failed_receipt)
    write_json(receipt_path, failed_receipt)
    state = dict(
        version=1,
        plan_id=plan_result["plan_id"],
        repair_plan_id=plan_result["repair_plan_id"],
        source=plan_result["source"],
        mode=mode,
        status="failed",
        attempts=attempts,
        latest_execution_id=exec_id,
        published_sets=dict(published_sets),
        completed_frames=list(completed_frames),
        rendered_frame_numbers=list(rendered_frame_numbers),
        cached_frame_numbers=list(cached_frame_numbers),
        recovered_corrupt_frames=list(recovered_corrupt_frames),
        failed_frame=failed_frame,
        error=err_info,
        artifact_set_id=None,
        last_completed_execution_id=prior.get("last_completed_execution_id") if prior else None,
        last_completed_artifact_set_id=prior.get("last_completed_artifact_set_id") if prior else None,
        updated=None,
    )
    _save_run_state(state_path, state)


def execute(
    w,
    request,
    expected_plan: str | None,
    *,
    registry: RendererRegistry | None = None,
    allow_render: bool = False,
    retry: bool = False,
    repair_cache: bool | None = None,
):
    """Execute local incremental rendering after explicit local authorization."""
    if type(allow_render) is not bool or type(retry) is not bool:
        raise ValueError("Render execution flags must be boolean")
    if expected_plan is None:
        if allow_render or retry:
            raise ValueError("Render execution flags require --execute PLAN_ID")
        return plan(w, request, registry, repair_cache=repair_cache)
    if not isinstance(expected_plan, str) or not _HEX24.fullmatch(expected_plan):
        raise ValueError("Invalid render plan_id")

    req, plan_result, runtime_tasks = _plan_internal(w, request, registry, repair_cache=repair_cache)
    key = plan_result["plan_id"]
    if expected_plan != key:
        raise ValueError("Render plan changed; inspect inputs and the new plan ID")
    if not allow_render:
        raise ValueError("Local render authorization required (--allow-render / allow_render=True)")
    if not plan_result["can_execute"]:
        reasons = "; ".join(b["message"] for b in plan_result["blockers"][:4])
        raise ValueError(f"Render plan is blocked: {reasons}")

    runs_root = folder(folder(w.workspace, "renders"), "runs")
    run_dir = folder(runs_root, key)
    state_path = run_dir / "state.json"
    manifest_doc = build_manifest(plan_result)
    plan_dependencies = _collect_plan_dependencies(runtime_tasks)

    with exclusive_lock(run_dir / "run.lock"):
        prior = _load_run_state(state_path)
        if prior is not None and not retry:
            if prior.get("status") == "running" or (
                prior.get("status") == "failed" and prior.get("mode", "local") == "local"
            ):
                raise ValueError("Interrupted or failed render; inspect status, then use --retry")
        attempts = (prior.get("attempts", 0) if prior else 0) + 1
        exec_id, exec_dir = _new_execution_dir(run_dir, key, attempts, "local")
        manifest_path = exec_dir / "render_manifest.json"
        receipt_path = exec_dir / "receipt.json"

        last_completed_exec = prior.get("last_completed_execution_id") if prior else None
        last_completed_set = prior.get("last_completed_artifact_set_id") if prior else None
        seeded_sets = _seed_published_sets(w, prior)
        state = dict(
            version=1,
            plan_id=key,
            repair_plan_id=plan_result["repair_plan_id"],
            source=plan_result["source"],
            mode="local",
            status="running",
            attempts=attempts,
            latest_execution_id=exec_id,
            published_sets=seeded_sets,
            completed_frames=[],
            rendered_frame_numbers=[],
            cached_frame_numbers=[],
            recovered_corrupt_frames=[],
            failed_frame=None,
            error=None,
            artifact_set_id=None,
            last_completed_execution_id=last_completed_exec,
            last_completed_artifact_set_id=last_completed_set,
            updated=None,
        )
        _save_run_state(state_path, state)
        write_json(manifest_path, manifest_doc)

        frame_payloads: dict[int, dict] = {}
        invocations: list[dict] = []
        per_shot_counts = _init_shot_counters(plan_result)
        current_frame: int | None = None
        created_set_dir: Path | None = None
        receipt_written = False
        completed_state = None
        frame_dir = exec_dir / ".frames"
        dep_memo: dict = {}

        try:
            w.video.unchanged()
            _verify_deps_unchanged(runtime_tasks, dep_memo)
            frame_dir.mkdir()
            with TemporaryDirectory(dir=run_dir, prefix=".deps-") as snap_dir:
                dep_snaps = _snapshot_dependencies(runtime_tasks, Path(snap_dir))
                for rt in runtime_tasks:
                    task = rt["task"]
                    adapter = rt["adapter"]
                    n = task["frame"]
                    sid = task["shot_id"]
                    current_frame = n
                    t0 = time.perf_counter()
                    reused = False
                    quarantined = None

                    # Pre-frame drift guard: verify video and all declared dependencies before reading/drawing.
                    # Like video.unchanged(), a file is re-hashed only when its stat changed.
                    w.video.unchanged()
                    _verify_deps_unchanged(runtime_tasks, dep_memo)

                    if task["cacheable"] and task["cache_key"]:
                        c_status, _, checked_sha, c_reason = inspect_cache_entry(
                            w,
                            task["cache_key"],
                            width=task["width"],
                            height=task["height"],
                            adapter_id=adapter.id,
                            adapter_version=adapter.version,
                            provenance="local",
                        )
                        if c_status == "hit":
                            png_path = _cache_entry_dir(w, task["cache_key"]) / "frame.png"
                            raw = png_path.read_bytes()
                            _, png_sha, pixel_sha = validate_png_bytes(
                                raw, task["width"], task["height"], f"cache-read:#{n}"
                            )
                            if png_sha != checked_sha:
                                raise ValueError(f"Cache changed during read at frame #{n}")
                            reused = True
                            per_shot_counts[sid]["cache_hits"] += 1
                            state["cached_frame_numbers"].append(n)
                            origin = "cache_hit"
                        elif c_status == "corrupt" and not req.repair_cache:
                            raise ValueError(
                                f"Corrupt cache detected at frame #{n} ({c_reason}); pass --repair-cache"
                            )

                    if not reused:
                        snapped_deps = tuple(dep_snaps[rel] for rel, _, _ in rt["dep_entries"])
                        frame_req = FrameRenderRequest(
                            frame=n,
                            time_q=task["time_q"],
                            end_q=task["end_q"],
                            pts=task["pts"],
                            time_base=task["time_base"],
                            shot_id=sid,
                            local_frame=task["local_frame"],
                            source_label=task["source_label"],
                            source_q=task["source_q"],
                            source_frame=task["source_frame"],
                            step_q=task["step_q"],
                            width=task["width"],
                            height=task["height"],
                            scene=task["scene"],
                            params=dict(task["params"]),
                            output_context=dict(task["output_context"]),
                            dependencies=snapped_deps,
                        )
                        _verify_files(snapped_deps, dep_memo)
                        image = adapter.render_frame(frame_req)
                        raw, png_sha, pixel_sha = encode_png_bytes(
                            image, task["width"], task["height"], f"render:#{n}"
                        )
                        del image
                        # Check both the project originals and the bytes exposed to the adapter.
                        _verify_files(snapped_deps, dep_memo)
                        w.video.unchanged()
                        _verify_deps_unchanged(runtime_tasks, dep_memo)
                        if task["cacheable"] and task["cache_key"]:
                            quarantined, was_corrupt = _commit_cache_entry(
                                w,
                                task["cache_key"],
                                raw,
                                width=task["width"],
                                height=task["height"],
                                adapter_id=adapter.id,
                                adapter_version=adapter.version,
                                provenance="local",
                                png_sha=png_sha,
                                pixel_sha=pixel_sha,
                                repair_cache=req.repair_cache,
                            )
                            if was_corrupt:
                                per_shot_counts[sid]["corrupt_recovered"] += 1
                                state["recovered_corrupt_frames"].append(n)
                        else:
                            per_shot_counts[sid]["bypass_cache"] += 1
                        per_shot_counts[sid]["rendered"] += 1
                        state["rendered_frame_numbers"].append(n)
                        origin = "rendered"

                    elapsed_ms = round((time.perf_counter() - t0) * 1000, 3)
                    frame_payloads[n] = dict(
                        path=_stage_png(frame_dir, n, raw),
                        png_sha256=png_sha,
                        pixel_sha256=pixel_sha,
                        cache_key=task["cache_key"],
                        shot_id=sid,
                        source_q=task["source_q"],
                        adapter=adapter.id,
                        adapter_version=adapter.version,
                        origin=origin,
                    )
                    invocations.append(
                        dict(
                            frame=n,
                            shot_id=sid,
                            source_q=task["source_q"],
                            source_frame=task["source_frame"],
                            adapter=adapter.id,
                            adapter_version=adapter.version,
                            cache_key=task["cache_key"],
                            cacheable=task["cacheable"],
                            cache_bypass_reason=task["cache_bypass_reason"],
                            action=origin,
                            png_sha256=png_sha,
                            pixel_sha256=pixel_sha,
                            quarantined_cache=quarantined,
                            duration_ms=elapsed_ms,
                        )
                    )
                    state["completed_frames"].append(n)
                    _save_run_state(state_path, state)

            w.video.unchanged()
            _verify_deps_unchanged(runtime_tasks)
            current_frame = None
            set_id, _, set_manifest_rel, created_new_set = _publish_artifact_set(
                w,
                plan_result,
                frame_payloads,
                provenance="local",
                execution_id=exec_id,
                plan_dependencies=plan_dependencies,
            )
            shutil.rmtree(frame_dir, ignore_errors=True)
            if created_new_set:
                created_set_dir = (w.root / set_manifest_rel).parent
            summary = dict(
                total_frames=len(runtime_tasks),
                cache_hits=len(state["cached_frame_numbers"]),
                rendered_frames=len(state["rendered_frame_numbers"]),
                ingested_frames=0,
                corrupt_recovered=len(state["recovered_corrupt_frames"]),
                bypass_cache_frames=sum(x["bypass_cache"] for x in per_shot_counts.values()),
                failed_frames=0,
                rendered_frame_numbers=list(state["rendered_frame_numbers"]),
                cached_frame_numbers=list(state["cached_frame_numbers"]),
                recovered_corrupt_frames=list(state["recovered_corrupt_frames"]),
            )
            receipt = dict(
                version=1,
                engine=__version__,
                mode="local",
                provenance="local",
                execution_id=exec_id,
                plan_id=key,
                repair_plan_id=plan_result["repair_plan_id"],
                artifact_set_id=set_id,
                source=plan_result["source"],
                status="completed",
                attempts=attempts,
                updated=_now(),
                protected_frames=plan_result["protected_frames"],
                protected_neighbors=plan_result["protected_neighbors"],
                budget=plan_result["budget"],
                summary=summary,
                shots=list(per_shot_counts.values()),
                invocations=invocations,
                artifacts={
                    "render_manifest.json": manifest_path.relative_to(w.root).as_posix(),
                    "render_set": set_manifest_rel,
                    "receipt.json": receipt_path.relative_to(w.root).as_posix(),
                    "state.json": state_path.relative_to(w.root).as_posix(),
                },
                next_action=(
                    f"阶段二：在 patch 步骤中指定 render_set={set_id}（与可选 audio_track），"
                    "重新预检并单独使用 --allow-patch 授权合成与音画验收。"
                ),
            )
            receipt["checksum"] = digest(receipt)
            write_json(receipt_path, receipt)
            receipt_written = True
            completed_state = state | dict(
                status="completed",
                artifact_set_id=set_id,
                published_sets={set_id: exec_id, **state["published_sets"]},
                last_completed_execution_id=exec_id,
                last_completed_artifact_set_id=set_id,
                failed_frame=None,
                error=None,
            )
            _save_run_state(state_path, completed_state)
            return receipt
        except BaseException as e:
            shutil.rmtree(frame_dir, ignore_errors=True)
            # An interrupt immediately AFTER os.replace must not undo a durable commit.
            if completed_state is not None and _load_run_state(state_path) == completed_state:
                raise
            if receipt_written:
                receipt_path.unlink(missing_ok=True)
            if created_set_dir is not None:
                shutil.rmtree(created_set_dir, ignore_errors=True)
            if not isinstance(e, Exception):
                raise
            failed_n = current_frame
            if failed_n is None:
                for rt in runtime_tasks:
                    if rt["task"]["frame"] not in state["completed_frames"]:
                        failed_n = rt["task"]["frame"]
                        break
            if failed_n is not None:
                for rt in runtime_tasks:
                    if rt["task"]["frame"] == failed_n:
                        per_shot_counts[rt["task"]["shot_id"]]["failed"] += 1
                        break
            try:
                _record_failed_attempt(
                    w,
                    run_dir=run_dir,
                    state_path=state_path,
                    exec_id=exec_id,
                    exec_dir=exec_dir,
                    manifest_doc=manifest_doc,
                    plan_result=plan_result,
                    mode="local",
                    attempts=attempts,
                    prior=prior,
                    completed_frames=state["completed_frames"],
                    rendered_frame_numbers=state["rendered_frame_numbers"],
                    cached_frame_numbers=state["cached_frame_numbers"],
                    recovered_corrupt_frames=state["recovered_corrupt_frames"],
                    failed_frame=failed_n,
                    err=e,
                    published_sets=state["published_sets"],
                )
            except OSError:
                pass
            raise


def ingest(
    w,
    request,
    expected_plan: str,
    source_dir: str,
    *,
    registry: RendererRegistry | None = None,
    allow_render: bool = False,
    retry: bool = False,
    repair_cache: bool | None = None,
):
    """All-or-nothing batch validation of externally rendered RGB PNGs; never pollutes local cache."""
    if type(allow_render) is not bool or type(retry) is not bool:
        raise ValueError("allow_render and retry must be boolean")
    if not isinstance(expected_plan, str) or not _HEX24.fullmatch(expected_plan):
        raise ValueError("Invalid render plan_id")
    if not allow_render:
        raise ValueError("Local render authorization required for PNG ingest (--allow-render)")

    req, plan_result, runtime_tasks = _plan_internal(w, request, registry, repair_cache=repair_cache)
    key = plan_result["plan_id"]
    if expected_plan != key:
        raise ValueError("Render plan changed; inspect inputs and the new plan ID")
    if not plan_result["can_export_manifest"]:
        reasons = "; ".join(b["message"] for b in plan_result["blockers"][:4])
        raise ValueError(f"Render plan has blocking errors: {reasons}")
    if plan_result["corrupt_frames"] and not req.repair_cache:
        raise ValueError(
            "Corrupt cache detected; inspect and pass --repair-cache before ingesting replacements"
        )

    runs_root = folder(folder(w.workspace, "renders"), "runs")
    run_dir = folder(runs_root, key)
    state_path = run_dir / "state.json"
    manifest_doc = build_manifest(plan_result)
    plan_dependencies = _collect_plan_dependencies(runtime_tasks)

    with exclusive_lock(run_dir / "run.lock"):
        prior = _load_run_state(state_path)
        if prior is not None and not retry:
            if prior.get("status") == "running" or (
                prior.get("status") == "failed" and prior.get("mode", "local") == "local"
            ):
                raise ValueError("Interrupted or failed render; inspect status, then use --retry")
        attempts = (prior.get("attempts", 0) if prior else 0) + 1
        exec_id, exec_dir = _new_execution_dir(run_dir, key, attempts, "external_ingest")
        manifest_path = exec_dir / "render_manifest.json"
        receipt_path = exec_dir / "receipt.json"
        current_frame: int | None = None

        seeded_sets = _seed_published_sets(w, prior)
        state = dict(
            version=1,
            plan_id=key,
            repair_plan_id=plan_result["repair_plan_id"],
            source=plan_result["source"],
            mode="external_ingest",
            status="running",
            attempts=attempts,
            latest_execution_id=exec_id,
            published_sets=seeded_sets,
            completed_frames=[],
            rendered_frame_numbers=[],
            cached_frame_numbers=[],
            recovered_corrupt_frames=[],
            failed_frame=None,
            error=None,
            artifact_set_id=None,
            last_completed_execution_id=prior.get("last_completed_execution_id") if prior else None,
            last_completed_artifact_set_id=prior.get("last_completed_artifact_set_id")
            if prior
            else None,
            updated=None,
        )
        _save_run_state(state_path, state)
        write_json(manifest_path, manifest_doc)
        created_set_dir: Path | None = None
        receipt_written = False
        completed_state = None
        # Run-local copies of validated PNGs, so the batch is not held in memory.
        frame_dir = exec_dir / ".frames"

        try:
            frame_dir.mkdir()
            # --- Phase A: Read-only full-batch validation (ZERO cache or artifact-set writes!) ---
            src_root = _resolve_project_dir(w, source_dir)
            expected_by_name = {f"{rt['task']['frame']:08d}.png": rt for rt in runtime_tasks}
            actual_entries = list(src_root.iterdir())
            actual_names = set()
            for entry in actual_entries:
                if entry.is_symlink() or not entry.is_file():
                    raise ValueError(f"Refusing non-file or symlink in ingest directory: {entry.name}")
                if entry.name not in expected_by_name:
                    raise ValueError(
                        f"Unauthorized or unexpected file in ingest directory: {entry.name}"
                    )
                actual_names.add(entry.name)
            missing = sorted(set(expected_by_name) - actual_names)
            if missing:
                raise ValueError(f"Missing rendered PNG frame(s): {', '.join(missing[:6])}")

            w.video.unchanged()
            _verify_deps_unchanged(runtime_tasks)

            validated: list[dict] = []
            for rt in runtime_tasks:
                task = rt["task"]
                adapter = rt["adapter"]
                n = task["frame"]
                current_frame = n
                fpath = src_root / task["expected_file"]
                if fpath.is_symlink() or not fpath.is_file():
                    raise ValueError(f"ingest:#{n}: missing or symlinked PNG")
                raw = fpath.read_bytes()
                _, png_sha, pixel_sha = validate_png_bytes(
                    raw, task["width"], task["height"], f"ingest:#{n}"
                )
                ext_cache_key = None
                if task["cacheable"]:
                    ext_cache_key = _frame_cache_key(
                        provenance="external_ingest",
                        adapter_id=adapter.id,
                        adapter_version=adapter.version,
                        adapter_kind=adapter.capabilities.kind,
                        shot_id=task["shot_id"],
                        source_label=task["source_label"],
                        scene=task["scene"],
                        source_q=task["source_q"],
                        source_frame=task["source_frame"],
                        step_q=task["step_q"],
                        width=task["width"],
                        height=task["height"],
                        params=task["params"],
                        output_context=task["output_context"],
                        dependencies=task["dependencies"],
                        bind_output_frame=adapter.capabilities.bind_output_frame,
                        output_frame=n,
                        local_frame=task["local_frame"],
                        time_q=task["time_q"],
                        end_q=task["end_q"],
                        pts=task["pts"],
                        time_base=task["time_base"],
                    )
                    c_status, _, _, c_reason = inspect_cache_entry(
                        w,
                        ext_cache_key,
                        width=task["width"],
                        height=task["height"],
                        adapter_id=adapter.id,
                        adapter_version=adapter.version,
                        provenance="external_ingest",
                    )
                    if c_status == "corrupt" and not req.repair_cache:
                        raise ValueError(
                            f"Corrupt external cache detected at frame #{n} ({c_reason}); pass --repair-cache"
                        )
                validated.append(
                    dict(
                        rt=rt,
                        frame=n,
                        fpath=fpath,
                        staged=_stage_png(frame_dir, n, raw),
                        png_sha=png_sha,
                        pixel_sha=pixel_sha,
                        ext_cache_key=ext_cache_key,
                    )
                )

            # Final pre-publish verification: inputs and source files stayed stable throughout Phase A.
            current_frame = None
            w.video.unchanged()
            _verify_deps_unchanged(runtime_tasks)
            for item in validated:
                if item["fpath"].is_symlink() or fingerprint(item["fpath"]) != item["png_sha"]:
                    current_frame = item["frame"]
                    raise ValueError(f"Ingest PNG changed during validation at frame #{item['frame']}")

            # --- Phase B: Atomic publish (ONLY reached after 100% of batch frames validated!) ---
            frame_payloads: dict[int, dict] = {}
            per_shot_counts = _init_shot_counters(plan_result, include_ingested=True)
            for item in validated:
                rt = item["rt"]
                task = rt["task"]
                adapter = rt["adapter"]
                n = item["frame"]
                sid = task["shot_id"]
                frame_payloads[n] = dict(
                    path=item["staged"],
                    png_sha256=item["png_sha"],
                    pixel_sha256=item["pixel_sha"],
                    cache_key=item["ext_cache_key"],
                    shot_id=sid,
                    source_q=task["source_q"],
                    adapter=adapter.id,
                    adapter_version=adapter.version,
                    origin="ingested",
                )

            invocations: list[dict] = []
            recovered = []
            for item in validated:
                rt = item["rt"]
                task = rt["task"]
                adapter = rt["adapter"]
                n = item["frame"]
                sid = task["shot_id"]
                current_frame = n
                quarantined = None
                if item["ext_cache_key"]:
                    # _commit_cache_entry re-validates these bytes against png_sha/pixel_sha.
                    quarantined, was_corrupt = _commit_cache_entry(
                        w,
                        item["ext_cache_key"],
                        item["staged"].read_bytes(),
                        width=task["width"],
                        height=task["height"],
                        adapter_id=adapter.id,
                        adapter_version=adapter.version,
                        provenance="external_ingest",
                        png_sha=item["png_sha"],
                        pixel_sha=item["pixel_sha"],
                        repair_cache=req.repair_cache,
                    )
                    if was_corrupt:
                        per_shot_counts[sid]["corrupt_recovered"] += 1
                        recovered.append(n)
                else:
                    per_shot_counts[sid]["bypass_cache"] += 1
                per_shot_counts[sid]["ingested"] += 1
                invocations.append(
                    dict(
                        frame=n,
                        shot_id=sid,
                        source_q=task["source_q"],
                        source_frame=task["source_frame"],
                        adapter=adapter.id,
                        adapter_version=adapter.version,
                        cache_key=item["ext_cache_key"],
                        cacheable=task["cacheable"],
                        cache_bypass_reason=task["cache_bypass_reason"],
                        action="ingested",
                        png_sha256=item["png_sha"],
                        pixel_sha256=item["pixel_sha"],
                        quarantined_cache=quarantined,
                        duration_ms=0.0,
                    )
                )
            current_frame = None
            # No new set is selectable if a cache entry failed. External slots are isolated
            # and never used to source a local frame or replace a submitted PNG.
            w.video.unchanged()
            _verify_deps_unchanged(runtime_tasks)
            set_id, _, set_manifest_rel, created_new_set = _publish_artifact_set(
                w,
                plan_result,
                frame_payloads,
                provenance="external_ingest",
                execution_id=exec_id,
                plan_dependencies=plan_dependencies,
            )
            shutil.rmtree(frame_dir, ignore_errors=True)
            if created_new_set:
                created_set_dir = (w.root / set_manifest_rel).parent
            summary = dict(
                total_frames=len(runtime_tasks),
                cache_hits=0,
                rendered_frames=0,
                ingested_frames=len(runtime_tasks),
                corrupt_recovered=len(recovered),
                bypass_cache_frames=sum(x["bypass_cache"] for x in per_shot_counts.values()),
                failed_frames=0,
                rendered_frame_numbers=[],
                cached_frame_numbers=[],
                ingested_frame_numbers=[rt["task"]["frame"] for rt in runtime_tasks],
                recovered_corrupt_frames=recovered,
            )
            receipt = dict(
                version=1,
                engine=__version__,
                mode="external_ingest",
                provenance="external_ingest",
                execution_id=exec_id,
                plan_id=key,
                repair_plan_id=plan_result["repair_plan_id"],
                artifact_set_id=set_id,
                source=plan_result["source"],
                status="completed",
                attempts=attempts,
                updated=_now(),
                protected_frames=plan_result["protected_frames"],
                protected_neighbors=plan_result["protected_neighbors"],
                budget=plan_result["budget"],
                summary=summary,
                shots=list(per_shot_counts.values()),
                invocations=invocations,
                artifacts={
                    "render_manifest.json": manifest_path.relative_to(w.root).as_posix(),
                    "render_set": set_manifest_rel,
                    "receipt.json": receipt_path.relative_to(w.root).as_posix(),
                    "state.json": state_path.relative_to(w.root).as_posix(),
                },
                next_action=(
                    f"阶段二：在 patch 步骤中指定 render_set={set_id}（与可选 audio_track），"
                    "重新预检并单独使用 --allow-patch 授权合成与音画验收。"
                ),
            )
            receipt["checksum"] = digest(receipt)
            write_json(receipt_path, receipt)
            receipt_written = True
            completed_state = state | dict(
                status="completed",
                completed_frames=[rt["task"]["frame"] for rt in runtime_tasks],
                recovered_corrupt_frames=recovered,
                artifact_set_id=set_id,
                published_sets={set_id: exec_id, **state["published_sets"]},
                last_completed_execution_id=exec_id,
                last_completed_artifact_set_id=set_id,
                failed_frame=None,
                error=None,
            )
            _save_run_state(state_path, completed_state)
            return receipt

        except BaseException as e:
            shutil.rmtree(frame_dir, ignore_errors=True)
            # An interrupt immediately AFTER os.replace must not undo a durable commit.
            if completed_state is not None and _load_run_state(state_path) == completed_state:
                raise
            if receipt_written:
                receipt_path.unlink(missing_ok=True)
            if created_set_dir is not None:
                shutil.rmtree(created_set_dir, ignore_errors=True)
            if not isinstance(e, (Exception, KeyboardInterrupt)):
                raise
            try:
                _record_failed_attempt(
                    w,
                    run_dir=run_dir,
                    state_path=state_path,
                    exec_id=exec_id,
                    exec_dir=exec_dir,
                    manifest_doc=manifest_doc,
                    plan_result=plan_result,
                    mode="external_ingest",
                    attempts=attempts,
                    prior=prior,
                    completed_frames=[],
                    rendered_frame_numbers=[],
                    cached_frame_numbers=[],
                    recovered_corrupt_frames=[],
                    failed_frame=current_frame,
                    err=e,
                    published_sets=state["published_sets"],
                )
            except OSError:
                pass
            raise


def load_execution_receipt(w, plan_id: str, execution_id: str) -> dict | None:
    """Load an immutable per-execution receipt for exact workbench and recovery linkage."""
    if not isinstance(plan_id, str) or not _HEX24.fullmatch(plan_id):
        return None
    if not isinstance(execution_id, str) or not _EXEC_ID.fullmatch(execution_id):
        return None
    path = w.workspace / "renders" / "runs" / plan_id / "executions" / execution_id / "receipt.json"
    if not path.exists() and not path.is_symlink():
        return None
    _no_symlink_chain(w.workspace, path)
    return _read_verified_receipt(path)


def status(w, plan_id: str) -> dict:
    """Read-only status and receipt inspection for cross-session recovery (reflects latest failure too)."""
    if not isinstance(plan_id, str) or not _HEX24.fullmatch(plan_id):
        raise ValueError("Invalid render plan_id")
    run_dir = w.workspace / "renders" / "runs" / plan_id
    if not run_dir.exists() and not run_dir.is_symlink():
        return dict(plan_id=plan_id, exists=False, status="not_found", state=None, receipt=None)
    _no_symlink_chain(w.workspace, run_dir)
    if run_dir.resolve() != run_dir or not run_dir.is_dir():
        raise ValueError("Linked render run directory")
    state = _load_run_state(run_dir / "state.json")
    receipt = None
    last_completed_receipt = None
    if state is not None:
        latest_exec = state.get("latest_execution_id")
        if latest_exec and state.get("status") != "running":
            receipt = load_execution_receipt(w, plan_id, latest_exec)
        last_ok_exec = state.get("last_completed_execution_id")
        if last_ok_exec and last_ok_exec != latest_exec:
            last_completed_receipt = load_execution_receipt(w, plan_id, last_ok_exec)
    if receipt is None and (not state or state.get("status") != "running"):
        legacy = run_dir / "receipt.json"
        if legacy.exists():
            receipt = _read_verified_receipt(legacy)
    return dict(
        plan_id=plan_id,
        exists=True,
        status=state["status"] if state else "unknown",
        mode=state.get("mode") if state else None,
        latest_execution_id=state.get("latest_execution_id") if state else None,
        artifact_set_id=state.get("artifact_set_id") if state else None,
        last_completed_artifact_set_id=state.get("last_completed_artifact_set_id") if state else None,
        error=state.get("error") if state else None,
        state=state,
        receipt=receipt,
        last_completed_receipt=last_completed_receipt,
    )
