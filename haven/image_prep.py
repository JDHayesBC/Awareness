"""Helpers for handing shared Haven images to the model (issue #430).

Stdlib + PIL only, so it imports without pulling in haven.bot.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

SEGMENT = "/shared-images/"

# Fallback rungs when the first JPEG is still over the byte cap: lower quality at the
# requested size first, then a smaller long side at the lowest quality.
_QUALITY_LADDER = (75, 65, 55)
_SIDE_LADDER = (1200, 1024)
_LAST_QUALITY = 55


def resolve_shared_image_path(img_url: str, base: Path) -> Path | None:
    """Map a relative or absolute /shared-images/ url to a path under ``base``.

    Returns None when the url has no usable remainder or would escape ``base``.
    The file need not exist.
    """
    try:
        # Decode BEFORE checking for traversal so %2e%2e cannot slip past.
        path = unquote(urlparse(img_url or "").path)
        if "\x00" in path:
            return None
        idx = path.find(SEGMENT)
        if idx < 0:
            return None
        remainder = path[idx + len(SEGMENT):]
        if not remainder or remainder.startswith("/") or remainder.startswith("\\"):
            return None
        if ".." in remainder.replace("\\", "/").split("/"):
            return None
        candidate = base / remainder
        if not candidate.resolve().is_relative_to(base.resolve()):
            return None
        return candidate
    except Exception:
        return None


def _flatten_to_rgb(im):
    """Return an RGB image; transparency is composited onto white."""
    from PIL import Image

    has_alpha = im.mode in ("RGBA", "LA", "PA") or (
        im.mode == "P" and "transparency" in im.info
    )
    if has_alpha:
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    return im.convert("RGB")


# Refuse to decode anything with more pixels than this (well above a phone camera's
# normal output, well below Pillow's own decompression-bomb error).
_MAX_PIXELS = 64_000_000


def prepare_image_for_model(
    src: Path,
    cache_dir: Path,
    max_side: int = 1568,
    quality: int = 85,
    small_enough_bytes: int = 600_000,
    max_bytes: int = 600_000,
) -> Path | None:
    """Return a path the model can Read safely, or None if there is none.

    ``src`` itself if already small; else a cached JPEG copy no larger than
    ``max_bytes`` where the ladder can manage it (the last attempt is kept if not).
    A missing file returns ``src``. An image over ``_MAX_PIXELS`` returns None
    whatever its byte size. On any other failure returns ``src`` only if it is
    within ``max_bytes``, otherwise None, so a huge original never reaches Read.
    """
    tmp = None
    try:
        if not src.exists():
            return src
        from PIL import Image, ImageOps

        st = src.stat()
        # Size + integer mtime in the name: a re-upload under the same name never
        # gets a stale cached copy, so reuse == "the file exists". Checked before
        # any decode, so the second bot to see an image pays nothing.
        out = cache_dir / (
            f"{src.parent.name}__{src.stem}_{st.st_size}_{int(st.st_mtime)}_{max_side}.jpg"
        )
        if out.exists():
            return out
        with Image.open(src) as im:
            if im.width * im.height > _MAX_PIXELS:
                print(
                    f"[image_prep] refusing {src}: {im.width}x{im.height} pixels",
                    file=sys.stderr,
                )
                return None
            im.seek(0)  # animated GIF/WebP: first frame only
            im = ImageOps.exif_transpose(im)  # before any resize
            if max(im.size) <= max_side and st.st_size <= small_enough_bytes:
                return src
            rgb = _flatten_to_rgb(im)

        def _fit(img, side):
            scale = side / max(img.size)
            if scale >= 1:
                return img
            return img.resize(
                (max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                Image.LANCZOS,
            )

        cache_dir.mkdir(parents=True, exist_ok=True)
        attempts = [(max_side, quality)]
        attempts += [(max_side, q) for q in _QUALITY_LADDER if q < quality]
        attempts += [(s, _LAST_QUALITY) for s in _SIDE_LADDER if s < max_side]
        # Unique temp name: several bots share this cache directory and see the
        # same image in the same second.
        tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
        fitted = _fit(rgb, max_side)  # the big resize happens once
        for side, q in attempts:
            img = fitted if side >= max_side else _fit(fitted, side)
            img.save(tmp, "JPEG", quality=q)
            if tmp.stat().st_size <= max_bytes:
                break
        os.replace(tmp, out)
        return out
    except Exception as e:
        print(f"[image_prep] could not prepare {src}: {e}", file=sys.stderr)
        if type(e).__name__ == "DecompressionBombError":
            return None
        try:
            return src if src.stat().st_size <= max_bytes else None
        except Exception:
            return None
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass


def build_image_note(img_url: str, shared_base: Path, cache_dir: Path) -> str:
    """Build the prompt note for an attached image. Pure apart from the cache write."""
    local_path = resolve_shared_image_path(img_url, shared_base)
    if local_path is None:
        return (
            "[ATTACHED IMAGE — the attached image could not be located "
            "on disk. Say so plainly and do not guess a path.]"
        )
    prepared = prepare_image_for_model(local_path, cache_dir)
    if prepared is None:
        return (
            "[ATTACHED IMAGE — the attached image could not be prepared for viewing "
            "(too large or unreadable). Say so plainly; do not try to Read it.]"
        )
    # Directive — earlier "[image — Read this file to see it: ...]"
    # was treated as descriptive metadata by some sessions and
    # skipped, leaving the entity claiming "I can't see images."
    # Make the action explicit and tool-mandated.
    return (
        f"[ATTACHED IMAGE — call Read('{prepared}') BEFORE responding "
        "so you can actually see it. Do not say you can't see images "
        "without trying Read on this path first.]"
    )
