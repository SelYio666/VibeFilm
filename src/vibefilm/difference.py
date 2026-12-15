"""Recheck a nominated area of the actual evidence images, never an arbitrary path."""

import math

from PIL import Image, ImageChops

from .media import fingerprint


def bounds(region, size):
    w, h = size
    if region is None:
        return 0, 0, w, h
    return (
        math.floor(region.x0 * w),
        math.floor(region.y0 * h),
        math.ceil(region.x1 * w),
        math.ceil(region.y1 * h),
    )


def evidence(folder, manifest, row, region):
    def checked(name):
        p = folder / name
        if p.is_symlink() or not p.is_file() or fingerprint(p) != manifest["hashes"].get(name):
            raise ValueError("Review image changed; repeat review")
        return p

    with Image.open(checked(row["file"])) as a:
        box = bounds(region, a.size)
        report = {"image_size": list(a.size), "box_xyxy": list(box)}
        if "reference" not in row:
            return report
        with Image.open(checked(row["reference"]["file"])) as b:
            if a.size != b.size or not manifest["comparable"]:
                return report | {"comparison": "geometry_mismatch"}
            delta = ImageChops.difference(a.crop(box).convert("RGB"), b.crop(box).convert("RGB"))
            r, g, b = delta.split()
            hist = ImageChops.lighter(ImageChops.lighter(r, g), b).histogram()
            count = sum(hist[24:])
            return report | {
                "comparison": "max_channel_delta_gte_24",
                "reference_frame": row["reference"]["frame"],
                "changed_pixels": count,
                "changed_fraction": round(count / sum(hist), 6),
            }
