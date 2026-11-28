"""Byte-exactness against the frozen v0 pixel stages (tests/reference/).

The stages are free to get faster, never to change a pixel: every stage,
every built-in preset and a seeded fuzz over the whole knob space must
produce exactly what the reference produces from the same input and the
same rng seed.

One caveat: vp8enc in realtime mode at its default `cpu-used=0` picks its
speed from how long frames take to encode, so its bitstream varies from
run to run (and under load) even with identical input. The chain tests
pin `cpu-used` through `pinned_vp8`, so the two runs they compare differ
only in the pixel stages.
"""
import gi
import numpy as np
import pytest

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from floficam.filter import chain as chain_mod
from floficam.filter import stages
from floficam.filter.chain import Chain
from floficam.filter.settings import (
    Analog,
    Codec,
    Knobs,
    Picture,
    Temporal,
    builtin_presets_path,
    load_presets,
)
from reference import stages_v0

W, H = 1280, 720
WIDTHS = (1280, 640, 320, 256, 160)
PALETTES = ("2", "cga", "gameboy", "win16", "web216")
DITHERS = ("none", "bayer4", "bayer8")
FRAME_NS = 1_000_000_000 // 30


def _planes(seed, w=W, h=H):
    rng = np.random.default_rng(seed)
    return (
        rng.integers(0, 256, size=(h, w), dtype=np.uint8),
        rng.integers(0, 256, size=(h // 2, w // 2, 2), dtype=np.uint8),
    )


def _flat(value, w=W, h=H):
    return (
        np.full((h, w), value, dtype=np.uint8),
        np.full((h // 2, w // 2, 2), value, dtype=np.uint8),
    )


def _smooth(seed, w=W, h=H, block=8):
    """Locally coherent colour, as a camera would give: the palette and
    dither paths see real neighbourhoods rather than per-pixel noise."""
    rng = np.random.default_rng(seed)
    cols = rng.integers(0, 256, size=(-(-h // block), -(-w // block), 3), dtype=np.uint8)
    rgb = np.repeat(np.repeat(cols, block, axis=0), block, axis=1)[:h, :w]
    return stages_v0.rgb_to_planes(np.ascontiguousarray(rgb))


def _inputs(w=W, h=H):
    yield _planes(0, w, h)
    yield _planes(1, w, h)
    yield _smooth(2, w, h)
    for v in (0, 1, 127, 128, 254, 255):
        yield _flat(v, w, h)


def _eq(got, want):
    gy, guv = got
    wy, wuv = want
    assert gy.dtype == wy.dtype == np.uint8 and guv.dtype == wuv.dtype == np.uint8
    assert np.array_equal(gy, wy)
    assert np.array_equal(guv, wuv)


# --- stages ------------------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_downscale(width):
    for p in _inputs():
        _eq(stages.downscale(p, width), stages_v0.downscale(p, width))


@pytest.mark.parametrize("width", WIDTHS)
@pytest.mark.parametrize("mode", ["blocky", "soft"])
def test_upscale(width, mode):
    h = width * H // W
    for p in _inputs(width, h):
        _eq(stages.upscale(p, mode), stages_v0.upscale(p, mode))


@pytest.mark.parametrize("width", WIDTHS)
def test_nv12_to_rgb(width):
    h = width * H // W
    for p in _inputs(width, h):
        assert np.array_equal(stages.nv12_to_rgb(p), stages_v0.nv12_to_rgb(p))


def _colour_pictures():
    for dither in DITHERS:
        for levels in (2, 3, 8, 64):
            yield Picture(colour="posterize", levels=levels, dither=dither)
        for palette in PALETTES:
            yield Picture(colour="palette", palette=palette, dither=dither)


@pytest.mark.parametrize("width", (640, 160))
def test_colour(width):
    h = width * H // W
    for pic in _colour_pictures():
        for p in _inputs(width, h):
            _eq(stages.colour(p, pic), stages_v0.colour(p, pic))


@pytest.mark.parametrize("tint", ["none", "mono", "sepia", "cctv"])
def test_tint(tint):
    for p in _inputs(320, 180):
        _eq(stages.tint(p, tint), stages_v0.tint(p, tint))


@pytest.mark.parametrize("shift,smear", [(0, 0), (2, 4), (16, 0), (0, 16), (5, 1)])
def test_chroma_bleed(shift, smear):
    for p in _inputs(640, 360):
        _eq(stages.chroma_bleed(p, shift, smear), stages_v0.chroma_bleed(p, shift, smear))


@pytest.mark.parametrize("strength", [0.0, 0.4, 1.0])
def test_scanlines(strength):
    for p in _inputs():
        _eq(stages.scanlines(p, strength), stages_v0.scanlines(p, strength))


def _sequence(n):
    return [_planes(10 + i) for i in range(n)]


@pytest.mark.parametrize("amount", [0.0, 0.15, 0.5, 1.0])
def test_grain(amount):
    got = stages.Grain(amount, np.random.default_rng(7))
    want = stages_v0.Grain(amount, np.random.default_rng(7))
    for p in _sequence(5):
        _eq(got.apply(p), want.apply(p))


@pytest.mark.parametrize("persistence", [0.0, 0.3, 0.95])
def test_shutter(persistence):
    got, want = stages.Shutter(persistence), stages_v0.Shutter(persistence)
    for p in _sequence(4):
        _eq(got.apply(p), want.apply(p))


def test_interlace():
    got, want = stages.Interlace(), stages_v0.Interlace()
    for p in _sequence(4):
        _eq(got.apply(p), want.apply(p))


# --- whole chain ------------------------------------------------------------


@pytest.fixture
def pinned_vp8(monkeypatch):
    """Deterministic vp8enc in every pipeline built while it is active:
    a negative `cpu-used` is a fixed speed (a positive one still adapts
    to encode time)."""
    real = Gst.parse_launch
    monkeypatch.setattr(Gst, "parse_launch", lambda d: real(d.replace("vp8enc ", "vp8enc cpu-used=-4 ")))


def _moving(i):
    yy, xx = np.mgrid[0:H, 0:W]
    y = ((xx + yy + 9 * i) % 200 + 16).astype(np.uint8)
    bx, by = (40 * i) % (W - 160), (24 * i) % (H - 160)
    y[by : by + 160, bx : bx + 160] = 235
    uv = np.empty((H // 2, W // 2, 2), dtype=np.uint8)
    uv[:, :, 0] = (np.arange(W // 2) * 200 // (W // 2) + 28)[None, :]
    uv[:, :, 1] = ((np.arange(H // 2) + 5 * i) % 200 + 28)[:, None]
    return y.tobytes() + uv.tobytes()


FRAMES = [_moving(i) for i in range(8)]


def _run(knobs, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(chain_mod, "stages", stages_v0)
    c = Chain(knobs, np.random.default_rng(0))
    try:
        outs = [c.process(f, i * FRAME_NS) for i, f in enumerate(FRAMES)]
    finally:
        c.close()
    return [o and o.frame for o in outs]


def _assert_chain_exact(knobs, monkeypatch):
    got = _run(knobs)
    with monkeypatch.context() as m:
        want = _run(knobs, m)
    assert got == want


PRESETS, _ = load_presets(builtin_presets_path(), None)


@pytest.mark.parametrize("pid", list(PRESETS))
def test_builtin_presets(pid, monkeypatch, pinned_vp8):
    _assert_chain_exact(PRESETS[pid].knobs, monkeypatch)


def _random_knobs(rng):
    def pick(xs):
        return xs[int(rng.integers(len(xs)))]

    return Knobs(
        temporal=Temporal(fps_cap=pick((30, 15, 10))),
        picture=Picture(
            width=pick(WIDTHS),
            upscale=pick(("blocky", "soft")),
            shutter=pick((0.0, 0.3, 0.9)),
            tint=pick(("none", "mono", "sepia", "cctv")),
            colour=pick(("true", "posterize", "palette")),
            levels=int(rng.integers(2, 65)),
            palette=pick(PALETTES),
            dither=pick(DITHERS),
        ),
        codec=Codec(
            kind=pick(("off", "off", "jpeg", "vp8")),
            jpeg_quality=int(rng.integers(1, 101)),
            vp8_kbps=int(rng.integers(16, 2001)),
            mosh=pick((0.0, 0.0, 0.5)),
        ),
        analog=Analog(
            interlace=bool(rng.integers(2)),
            chroma_shift=int(rng.integers(0, 17)),
            chroma_smear=int(rng.integers(0, 17)),
            scanlines=pick((0.0, 0.4, 1.0)),
            grain=pick((0.0, 0.15, 1.0)),
        ),
    )


@pytest.mark.parametrize("seed", range(24))
def test_random_knobs(seed, monkeypatch, pinned_vp8):
    _assert_chain_exact(_random_knobs(np.random.default_rng(seed)), monkeypatch)
