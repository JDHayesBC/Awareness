"""Tests for haven.image_prep (issue #430). Pure functions, temp dirs only."""

from __future__ import annotations

import os

from PIL import Image

from haven.image_prep import (
    build_image_note,
    prepare_image_for_model,
    resolve_shared_image_path,
)


# ---- path resolution -------------------------------------------------------

def test_relative_url(tmp_path):
    assert resolve_shared_image_path("/shared-images/u/f.jpg", tmp_path) == tmp_path / "u" / "f.jpg"


def test_absolute_url(tmp_path):
    assert resolve_shared_image_path("https://h.example/shared-images/u/f.jpg", tmp_path) == tmp_path / "u" / "f.jpg"


def test_absolute_url_port_query(tmp_path):
    url = "http://h.example:8080/shared-images/u/f.jpg?v=2"
    assert resolve_shared_image_path(url, tmp_path) == tmp_path / "u" / "f.jpg"


def test_no_segment(tmp_path):
    assert resolve_shared_image_path("https://h.example/other/u/f.jpg", tmp_path) is None


def test_empty_remainder(tmp_path):
    assert resolve_shared_image_path("/shared-images/", tmp_path) is None


def test_dotdot_escape(tmp_path):
    assert resolve_shared_image_path("/shared-images/../etc/passwd", tmp_path) is None
    assert resolve_shared_image_path("/shared-images/u/../../x.jpg", tmp_path) is None


def test_percent_encoded_dotdot(tmp_path):
    assert resolve_shared_image_path("/shared-images/%2e%2e/etc/passwd", tmp_path) is None
    assert resolve_shared_image_path("/shared-images/u/%2E%2E/%2e%2e/x.jpg", tmp_path) is None


def test_nul_byte(tmp_path):
    assert resolve_shared_image_path("/shared-images/u/f%00.jpg", tmp_path) is None


def test_absolute_remainder(tmp_path):
    assert resolve_shared_image_path("/shared-images//etc/passwd", tmp_path) is None


def test_outside_base_via_symlink(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "link").symlink_to(outside)
    assert resolve_shared_image_path("/shared-images/link/f.jpg", base) is None


# ---- preparation -----------------------------------------------------------

def _noise(path, size=(3000, 4000)):
    Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)).save(path, "JPEG", quality=95)


def test_downscale_gradient(tmp_path):
    src = tmp_path / "jeff" / "grad.jpg"
    src.parent.mkdir()
    im = Image.new("RGB", (3000, 4000))
    im.putdata([(x % 256, (x // 3000) % 256, 128) for x in range(3000 * 4000)])
    im.save(src, "JPEG", quality=100, subsampling=0)
    assert src.stat().st_size > 1_048_576
    cache = tmp_path / "cache"
    out = prepare_image_for_model(src, cache)
    assert out is not None and out != src and out.parent == cache
    with Image.open(out) as o:
        assert max(o.size) == 1568
    assert out.stat().st_size < 700_000


def test_noise_respects_byte_cap_or_last_rung(tmp_path):
    src = tmp_path / "jeff" / "noise.jpg"
    src.parent.mkdir()
    _noise(src)
    out = prepare_image_for_model(src, tmp_path / "cache")
    assert out is not None
    size = out.stat().st_size
    with Image.open(out) as o:
        long_side = max(o.size)
        qt = o.quantization
    if size > 600_000:
        # Ladder exhausted: must be the final rung, 1024px at quality 55.
        assert long_side == 1024
        ref = tmp_path / "ref.jpg"
        Image.new("RGB", (8, 8)).save(ref, "JPEG", quality=55)
        with Image.open(ref) as r:
            assert qt == r.quantization
    else:
        assert size <= 600_000


def test_small_unchanged(tmp_path):
    src = tmp_path / "s.jpg"
    Image.new("RGB", (200, 100), "red").save(src, "JPEG")
    assert prepare_image_for_model(src, tmp_path / "cache") == src
    assert not (tmp_path / "cache").exists()


def test_missing_returns_src(tmp_path):
    src = tmp_path / "nope.jpg"
    assert prepare_image_for_model(src, tmp_path / "cache") == src


def test_cache_reuse(tmp_path):
    src = tmp_path / "jeff" / "photo.jpg"
    src.parent.mkdir()
    _noise(src, (2000, 2500))
    cache = tmp_path / "cache"
    first = prepare_image_for_model(src, cache)
    assert first != src
    m = first.stat().st_mtime_ns
    second = prepare_image_for_model(src, cache)
    assert second == first and second.stat().st_mtime_ns == m


def test_reupload_same_name_not_stale(tmp_path):
    src = tmp_path / "jeff" / "photo.jpg"
    src.parent.mkdir()
    _noise(src, (2000, 2500))
    first = prepare_image_for_model(src, tmp_path / "cache")
    _noise(src, (2100, 2600))
    os.utime(src, (1_900_000_000, 1_900_000_000))
    second = prepare_image_for_model(src, tmp_path / "cache")
    assert second != first


def test_corrupt_small_returns_src(tmp_path):
    src = tmp_path / "bad.jpg"
    src.write_bytes(b"not an image" * 10)
    assert prepare_image_for_model(src, tmp_path / "cache") == src


def test_corrupt_large_returns_none(tmp_path):
    src = tmp_path / "bad.jpg"
    src.write_bytes(b"x" * 700_000)
    assert prepare_image_for_model(src, tmp_path / "cache") is None


def test_exif_orientation_applied_before_resize(tmp_path):
    src = tmp_path / "u" / "rot.jpg"
    src.parent.mkdir()
    exif = Image.Exif()
    exif[0x0112] = 6  # stored 400x200 displays as 200x400
    Image.new("RGB", (400, 200), "blue").save(src, "JPEG", exif=exif)
    out = prepare_image_for_model(src, tmp_path / "cache", max_side=100)
    assert out is not None and out != src
    with Image.open(out) as o:
        assert o.size == (50, 100)


def test_rgba_png_becomes_rgb_jpeg_on_white(tmp_path):
    src = tmp_path / "u" / "a.png"
    src.parent.mkdir()
    Image.new("RGBA", (800, 600), (255, 0, 0, 0)).save(src, "PNG")  # fully transparent
    out = prepare_image_for_model(src, tmp_path / "cache", max_side=300)
    assert out is not None and out != src
    with Image.open(out) as o:
        o.load()
        assert o.mode == "RGB" and max(o.size) == 300
        assert min(o.getpixel((10, 10))) > 240


def test_p_mode_two_frame_gif(tmp_path):
    src = tmp_path / "u" / "anim.gif"
    src.parent.mkdir()
    f1 = Image.new("P", (800, 600), 0)
    f2 = Image.new("P", (800, 600), 1)
    f1.save(src, "GIF", save_all=True, append_images=[f2])
    out = prepare_image_for_model(src, tmp_path / "cache", max_side=300)
    assert out is not None and out != src
    with Image.open(out) as o:
        o.load()
        assert o.mode == "RGB" and max(o.size) == 300


def test_la_mode(tmp_path):
    src = tmp_path / "u" / "la.png"
    src.parent.mkdir()
    Image.new("LA", (800, 600), (100, 255)).save(src, "PNG")
    out = prepare_image_for_model(src, tmp_path / "cache", max_side=300)
    assert out is not None and out != src
    with Image.open(out) as o:
        o.load()
        assert o.mode == "RGB"


def test_pixel_cap_returns_none_even_when_small(tmp_path, monkeypatch):
    import haven.image_prep as ip

    monkeypatch.setattr(ip, "_MAX_PIXELS", 10_000)
    src = tmp_path / "big.png"
    Image.new("RGB", (200, 100), "red").save(src, "PNG")
    assert src.stat().st_size < 600_000
    assert prepare_image_for_model(src, tmp_path / "cache") is None


def test_cache_hit_does_not_decode(tmp_path, monkeypatch):
    src = tmp_path / "jeff" / "photo.jpg"
    src.parent.mkdir()
    _noise(src, (2000, 2500))
    cache = tmp_path / "cache"
    first = prepare_image_for_model(src, cache)
    assert first is not None and first != src

    def boom(*a, **k):
        raise AssertionError("decoded on a cache hit")

    monkeypatch.setattr(Image, "open", boom)
    assert prepare_image_for_model(src, cache) == first


def test_no_temp_file_left_behind(tmp_path):
    src = tmp_path / "jeff" / "photo.jpg"
    src.parent.mkdir()
    _noise(src, (2000, 2500))
    cache = tmp_path / "cache"
    prepare_image_for_model(src, cache)
    assert [p.name for p in cache.iterdir() if p.name.endswith(".tmp")] == []


# ---- build_image_note ------------------------------------------------------

def test_note_unlocatable(tmp_path):
    note = build_image_note("https://example.invalid/other/f.jpg", tmp_path, tmp_path / "c")
    assert "could not be located on disk. Say so plainly and do not guess a path." in note
    assert "Read(" not in note


def test_note_unpreparable(tmp_path):
    base = tmp_path / "shared"
    (base / "u").mkdir(parents=True)
    (base / "u" / "f.jpg").write_bytes(b"x" * 700_000)
    note = build_image_note("/shared-images/u/f.jpg", base, tmp_path / "c")
    assert "could not be prepared for viewing" in note
    assert "Say so plainly" in note
    assert "Read(" not in note


def test_note_directive_uses_cache_path_for_absolute_url(tmp_path):
    base = tmp_path / "shared"
    (base / "u").mkdir(parents=True)
    src = base / "u" / "f.jpg"
    _noise(src, (2000, 2500))
    cache = tmp_path / "c"
    note = build_image_note("https://example.invalid/shared-images/u/f.jpg", base, cache)
    assert note.startswith(f"[ATTACHED IMAGE — call Read('{cache}")
    assert str(cache) in note and str(src) not in note
    assert note.endswith(
        "BEFORE responding so you can actually see it. Do not say you can't see images "
        "without trying Read on this path first.]"
    )
