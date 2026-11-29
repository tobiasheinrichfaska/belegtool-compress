# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 7 (R7-7): one deterministic guard per real surviving mutant of the round-7 mutation run (the
equivalent mutants are justified in the PR). Numbers (#NN) refer to the mutation harness list."""
import io
import types

import pytest

from belegtool_compress import compress as C
from belegtool_compress import cpu, pdfinfo, raster
from synth import make_pdf


@pytest.mark.parametrize("name,bad", [("png_compress_level", 10), ("png_compress_level", -2),
                                      ("jpeg_quality", 0), ("jpeg_quality", 101), ("jpeg_quality_color", 101)])
def test_codec_setting_ranges_match_the_docs(name, bad):
    with pytest.raises(ValueError):
        C.CompressionConfig(**{name: bad})
    C.CompressionConfig(jpeg_quality=100, jpeg_quality_color=1, png_compress_level=-1)
    C.CompressionConfig(png_compress_level=9)


def test_methods_must_be_a_tuple_or_list():
    with pytest.raises(ValueError):
        C.CompressionConfig(methods={"jpg", "png"})
    assert C.CompressionConfig(methods=["jpg"]).methods == ("jpg",)


def test_fractional_scaled_dpi_truncates():
    """#25: 100 dpi * (1240/1600) = 77.5 -> 77 (int), not round() = 78."""
    assert C._page_scale(1600, 1000, 100, C.DEFAULT_CONFIG)[0] == 77


@pytest.mark.parametrize("method", ["jpg", "png"])
def test_rgb_colorspace_keeps_colour_and_gray_does_not(method):
    """#29: colorspace="rgb" renders colour for jpg/png; the default grey strips it."""
    data = make_pdf(rects=[(0, 0, 300, 300, (1, 0, 0))])

    def lower_left(cfg):
        out = C.reencode_pdf_structure(C._render_pdf_as_images(data, dpi=72, method=method, config=cfg))
        with raster.open_pdf(out) as s:
            img = s.render(0, 72).convert("RGB")
        return img.getpixel((10, img.height - 10))

    r, g, b = lower_left(C.CompressionConfig(colorspace="rgb"))
    assert r > 200 and g < 60 and b < 60
    r, g, b = lower_left(C.CompressionConfig(colorspace="gray"))
    assert abs(r - g) < 6 and abs(g - b) < 6


def test_closed_document_reports_zero_pages():
    """#44."""
    s = raster.open_pdf(make_pdf(pages=3))
    assert s.page_count == 3
    s.close()
    assert s.page_count == 0


def test_bitmap_backstop_refuses_between_256_and_512_megapixels():
    """#47: 14400 x 14400 pt at 90 dpi = 18000^2 = 324 MP: refused up front (no 1.3 GB allocation)."""
    data = make_pdf([{"mediabox": [0, 0, 14400, 14400]}])
    with raster.open_pdf(data) as s:
        with pytest.raises(raster.RasterError):
            s.render(0, 90)


def test_pdfinfo_accepts_a_bytesio():
    """#50: the type hint promises ``BytesIO``."""
    data = make_pdf(pages=2, size=(300, 400))
    assert pdfinfo.page_dims(io.BytesIO(data)) == pdfinfo.page_dims(data) == [(300.0, 400.0)] * 2


def test_non_numeric_cropbox_entry_counts_as_zero_not_one():
    """#58: /CropBox [0 0 /Foo 842] is an empty box (ignored -> the MediaBox page), not a 1 pt wide page.
    (A bad MediaBox never reaches pdfinfo: qpdf repairs it on open.)"""
    import pikepdf
    with pikepdf.open(io.BytesIO(make_pdf(size=(300, 400)))) as pdf:
        pdf.pages[0].obj.CropBox = pikepdf.Array([0, 0, pikepdf.Name.Foo, 400])
        buf = io.BytesIO()
        pdf.save(buf)
    assert b"/Foo" in buf.getvalue()
    assert pdfinfo.page_dims(buf.getvalue()) == [(300.0, 400.0)]


def test_filetime_combines_high_and_low_dwords():
    """#73 (pure, so it runs on every OS)."""
    ft = types.SimpleNamespace(dwHighDateTime=3, dwLowDateTime=5)
    assert cpu._filetime(ft) == (3 << 32) | 5


@pytest.mark.parametrize("conv", [bytes, bytearray, memoryview])
def test_error_fallbacks_of_the_public_helpers_return_exact_bytes(conv):
    """The helpers return their input when the document cannot be processed: as ``bytes``, never the caller's object."""
    garbage = conv(b"%PDF-1.4 kaputt, not a document")
    assert type(C.recompress_with_pikepdf(garbage)) is bytes
    assert type(C.reencode_pdf_structure(garbage)) is bytes
    assert C.recompress_with_pikepdf(garbage) == bytes(garbage)
    assert type(C.compress_pdf_bytes(garbage, dpi=72, method="jpg")) is bytes
