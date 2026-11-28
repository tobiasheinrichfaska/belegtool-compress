# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Audit round 2 (R2-1..R2-6) + tests that kill the surviving mutants of the round-2 mutation run."""
import io
import logging
import struct
import zlib

import pikepdf
import pytest
from PIL import Image

from belegtool_compress import CompressionFailed, cpu, pixels, raster
from belegtool_compress import compress as C
from test_compress_strict import _noisy_pdf


def _page_pdf(w, h, n=1) -> bytes:
    pdf = pikepdf.Pdf.new()
    for _ in range(n):
        pdf.add_blank_page(page_size=(w, h))
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


# --- R2-1: strict returns any non-empty candidate set ---------------------------------------

def test_strict_returns_pikepdf_candidate_when_all_render_methods_fail(monkeypatch):
    data = _noisy_pdf()

    def boom(*a, **k):
        raise RuntimeError("render kaputt")

    monkeypatch.setattr(C, "_render_pdf_as_images", boom)
    monkeypatch.setattr(C, "recompress_with_pikepdf", _small)
    res = C.compress_all_methods(data, dpi=100, strict=True)
    assert list(res) == ["pikepdf"]


def _small(b):
    # a valid 2-page PDF that is smaller than the (noisy) input
    return _page_pdf(10, 10, 2)


def test_strict_no_candidates_with_one_failed_method_raises_with_errors(monkeypatch):
    data = _page_pdf(200, 200, 2)  # tiny: nothing can be smaller
    bigger = _noisy_pdf()  # 2 pages, much larger than ``data``

    def flaky(input_bytes, dpi, method, config, cancel, **kw):
        if method == "jpg":
            raise RuntimeError("JPEG zu gross")
        return bigger  # "png" worked but is larger -> no candidate

    monkeypatch.setattr(C, "_render_pdf_as_images", flaky)
    monkeypatch.setattr(C, "recompress_with_pikepdf", lambda b: b)
    cfg = C.CompressionConfig(methods=("jpg", "png", "pikepdf"))
    with pytest.raises(CompressionFailed) as ei:
        C.compress_all_methods(data, dpi=100, config=cfg, strict=True)
    assert set(ei.value.errors) == {"jpg"}
    assert "JPEG zu gross" in ei.value.errors["jpg"]
    assert "jpg" in str(ei.value) and "JPEG zu gross" in str(ei.value)
    # default stays historic
    assert C.compress_all_methods(data, dpi=100, config=cfg) == {}


def test_strict_no_candidates_no_errors_is_empty(monkeypatch):
    data = _page_pdf(200, 200, 2)
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda *a, **k: _noisy_pdf())
    monkeypatch.setattr(C, "recompress_with_pikepdf", lambda b: b)
    assert C.compress_all_methods(data, dpi=100, strict=True) == {}


def test_unreadable_source_error_carries_errors_attr():
    with pytest.raises(CompressionFailed) as ei:
        C.compress_all_methods(b"not a pdf", dpi=100, strict=True)
    assert isinstance(ei.value.errors, dict)


def test_tall_receipt_roll_at_600dpi_is_not_a_failure():
    """100x14400 pt at 600 dpi used to exceed JPEG's 65500 px limit -> jpg errored -> false 'failed'/no-gain."""
    data = _page_pdf(100, 14400)
    cfg = C.CompressionConfig(methods=("jpg",))
    assert C.compress_all_methods(data, dpi=600, config=cfg, strict=True) == {}


@pytest.mark.parametrize("w,h", [(100, 14400), (14400, 100), (50, 5000), (595, 842), (1, 1)])
def test_capped_dpi_keeps_each_side_within_jpeg_limit(w, h):
    d = pixels.capped_dpi_for_size(w, h, 600)
    assert d >= 1
    assert w * d / 72 <= 65000 and h * d / 72 <= 65000
    if (w, h) == (595, 842):
        assert d == 600  # unaffected


# --- R2-3 ------------------------------------------------------------------------------------

def test_dpi_rel_never_zero_for_huge_width():
    seen = []

    class Doc:
        def page_size(self, i):
            return (100000.0, 100.0)

        def render(self, i, dpi, gray=False):
            seen.append(dpi)
            return Image.new("RGB", (4, 4), "white")

    C._render_one_page(Doc(), 0, 100, "jpg", C.DEFAULT_CONFIG, "RGB")
    assert seen and seen[0] >= 1


# --- R2-5 / R2-6 -----------------------------------------------------------------------------

@pytest.mark.parametrize("conv", [bytearray, memoryview])
def test_open_pdf_accepts_bytes_like(conv):
    with raster.open_pdf(conv(_page_pdf(200, 100))) as doc:
        assert doc.page_count == 1


def test_worker_override_warning_logged_once(caplog):
    cpu._WARNED_OVERRIDES.clear()
    env = {"BELEG_WORKERS": "abc"}
    with caplog.at_level(logging.WARNING, logger="belegtool_compress"):
        for _ in range(3):
            cpu.worker_count(env=env, cpu_count=8, remote=False)
    assert sum("BELEG_WORKERS" in r.getMessage() for r in caplog.records) == 1


# --- mutation survivors ------------------------------------------------------------------------

def test_identical_page_images_are_stored_once():
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (10, 200, 30)).save(buf, format="JPEG")
    jpg = buf.getvalue()
    out = C._assemble_pdf([(i, jpg, 200.0, 150.0) for i in range(10)])
    with pikepdf.open(io.BytesIO(out)) as pdf:
        objs = {pg.Resources.XObject.Im0.objgen for pg in pdf.pages}
        assert len(pdf.pages) == 10 and len(objs) == 1
    other = Image.new("RGB", (40, 30), (200, 10, 30))
    buf2 = io.BytesIO()
    other.save(buf2, format="JPEG")
    out2 = C._assemble_pdf([(0, jpg, 200.0, 150.0), (1, buf2.getvalue(), 200.0, 150.0)])
    with pikepdf.open(io.BytesIO(out2)) as pdf:
        assert len({pg.Resources.XObject.Im0.objgen for pg in pdf.pages}) == 2


def _png(depth=8, ctype=2, interlace=0, extra=()):
    def chunk(t, body):
        return struct.pack(">I", len(body)) + t + body + struct.pack(">I", zlib.crc32(t + body))
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, depth, ctype, 0, 0, interlace))
    for t, body in extra:
        out += chunk(t, body)
    return out + chunk(b"IDAT", zlib.compress(b"\x00" * 64)) + chunk(b"IEND", b"")


def test_png_idat_accepts_plain_8bit_rgb_and_grey():
    assert C._png_idat(_png(8, 2, 0))[:3] == (2, 2, 2)
    assert C._png_idat(_png(8, 0, 0))[2] == 0


@pytest.mark.parametrize("kw", [
    dict(depth=16, ctype=2, interlace=0),   # depth gate alone
    dict(depth=8, ctype=6, interlace=0),    # colour-type gate alone (RGBA)
    dict(depth=8, ctype=4, interlace=0),    # grey+alpha
    dict(depth=8, ctype=2, interlace=1),    # interlace gate alone
])
def test_png_idat_refuses_unsafe_png(kw):
    assert C._png_idat(_png(**kw)) is None


def test_png_idat_refuses_trns_and_plte():
    assert C._png_idat(_png(8, 2, 0, extra=[(b"tRNS", b"\x00\x00\x00\x00\x00\x00")])) is None
    assert C._png_idat(_png(8, 2, 0, extra=[(b"PLTE", b"\x00" * 3)])) is None


def test_unsafe_pngs_still_render_correctly_through_generic_path():
    im = Image.new("I;16", (8, 8), 40000)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    pdf = pikepdf.Pdf.new()
    xobj, w, h = C._image_xobject(pdf, buf.getvalue())
    assert (w, h) == (8, 8) and xobj.get("/Predictor") is None
    assert xobj.Filter == pikepdf.Name.FlateDecode


@pytest.mark.parametrize("bad", [-1, 0, -2.5])
def test_unit_of_ignores_non_positive_user_unit(bad):
    assert raster._unit_of({"/UserUnit": bad}) == 1.0
    assert raster._unit_of({"/UserUnit": 2}) == 2.0
    assert raster._unit_of({}) == 1.0


def test_user_unit_cache_evicts():
    saved = list(raster._UU_CACHE)
    try:
        raster._UU_CACHE.clear()
        keep = [b"%PDF-" + bytes([65 + i]) * 10 for i in range(raster._UU_MAX + 3)]
        for raw in keep:
            raster._user_units(raw)
        assert len(raster._UU_CACHE) == raster._UU_MAX
        assert raster._UU_CACHE[-1][0] is keep[-1]
    finally:
        raster._UU_CACHE[:] = saved


def test_max_bitmap_pixels_guard(monkeypatch):
    monkeypatch.setattr(raster, "MAX_BITMAP_PIXELS", 1)
    with raster.open_pdf(_page_pdf(200, 100)) as doc:
        with pytest.raises(raster.RasterError, match="zu groß"):
            doc.render(0, 72)


def _sampler(*samples):
    it = iter(samples)
    return cpu.SystemCpuSampler(reader=lambda: next(it))


def test_sampler_zero_and_negative_delta_is_idle():
    s = _sampler((10, 20, 30), (10, 20, 30), (5, 10, 10))
    assert s.load() == 0.0  # baseline
    assert s.load() == 0.0  # two samples on the same tick: no ZeroDivisionError
    assert s.load() == 0.0  # counter went backwards


def test_sampler_clamps_to_unit_interval():
    # kernel includes idle: d_total=100; idle went backwards by 50 -> busy 150 -> clamp 1.0
    assert _sampler((100, 0, 0), (50, 100, 0)).__class__  # noqa
    s = _sampler((100, 0, 0), (50, 100, 0))
    s.load()
    assert s.load() == 1.0
    # idle delta larger than total -> negative busy -> clamp 0.0
    s = _sampler((0, 0, 0), (150, 100, 0))
    s.load()
    assert s.load() == 0.0
    s = _sampler((0, 0, 0), (50, 100, 0))
    s.load()
    assert s.load() == 0.5
