# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 6 (R6-8): one deterministic guard per real surviving mutant of the round-6 mutation run.
Each docstring names the behaviour it pins (and the mutant it kills)."""
import io
import re
import zlib
from pathlib import Path

import pikepdf
import pytest
from PIL import Image

import belegtool_compress
from belegtool_compress import compress as C
from belegtool_compress import pdfinfo, pixels, raster


def _pdf(pages=1, size=(200, 200), **page_keys) -> bytes:
    pdf = pikepdf.Pdf.new()
    for _ in range(pages):
        pdf.add_blank_page(page_size=size)
    for k, v in page_keys.items():
        pdf.pages[0].obj["/" + k] = v
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def test_long_edge_and_legacy_width_cap_combine_to_the_stricter_scale():
    """#2/#2b: long edge binding (700x3000 -> 1240 high) and width binding (1500x2000 -> 595 wide) in one config."""
    cfg = C.CompressionConfig(max_width_pt=595)
    _d, w, h = C._page_scale(700, 3000, 150, cfg)
    assert h == pytest.approx(1240) and w == pytest.approx(700 * 1240 / 3000)
    _d, w, h = C._page_scale(1500, 2000, 150, cfg)
    assert w == pytest.approx(595) and h == pytest.approx(2000 * 595 / 1500)


def test_pixel_budget_is_applied_to_the_page_as_rendered():
    """#4: 14400x14400 pt at 600 DPI is scaled to 1240 pt (dpi 51) but the BITMAP is the 14400 pt page: stay in budget."""
    cfg = C.DEFAULT_CONFIG
    assert C._page_pixels(14400, 14400, 600, cfg) <= pixels.MAX_RENDER_PIXELS
    d, _w, _h = C._page_scale(14400, 14400, 600, cfg)
    assert d < 51                                   # reduced below the scaled dpi by the budget


def test_side_cap_is_tight():
    """#73: the per-side cap lands just under MAX_SIDE_PIXELS, not at half of it."""
    d = pixels.capped_dpi_for_size(14400, 100, 5000)
    assert d == int(pixels.MAX_SIDE_PIXELS * 72.0 / 14400)
    assert 14400 * d / 72.0 > pixels.MAX_SIDE_PIXELS * 0.99


def test_page_count_guard_error_returns_the_input(monkeypatch):
    """#13: if counting the pages of the result fails, the input comes back (no exception, no unchecked file)."""
    data = _pdf()
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda *a, **k: _pdf(1, (50, 50)))

    def boom(_data):
        raise RuntimeError("boom")

    monkeypatch.setattr(C, "_strict_page_count", boom)
    assert C.compress_pdf_bytes(data) == data


def test_unreadable_source_failure_chains_its_cause():
    """#17: CompressionFailed(strict) keeps the original exception as __cause__."""
    with pytest.raises(C.CompressionFailed) as ei:
        C.compress_all_methods(b"not a pdf at all", strict=True)
    assert ei.value.__cause__ is not None


def test_content_stream_keeps_six_decimals():
    """#32: image placement is written with 6 decimals (page 100.123456 pt wide, within 1e-5)."""
    buf = io.BytesIO()
    Image.new("L", (100, 50), 128).save(buf, "JPEG")
    out = C._assemble_pdf([(0, buf.getvalue(), 100.123456, 50.061728)])
    with pikepdf.open(io.BytesIO(out)) as pdf:
        stream = pdf.pages[0].Contents.read_bytes().decode()
    dw, dh, x, y = (float(v) for v in re.match(r"q (\S+) 0 0 (\S+) (\S+) (\S+) cm", stream).groups())
    assert dw == pytest.approx(100.123456, abs=1e-5) and dh == pytest.approx(50.061728, abs=1e-5)
    assert x == pytest.approx(0, abs=1e-5) and y == pytest.approx(0, abs=1e-5)


def test_reencode_failure_returns_the_input():
    """#34: README: the structural helpers 'return their input on error'."""
    assert C.reencode_pdf_structure(b"junk") == b"junk"


def test_recompress_failure_returns_the_input():
    assert C.recompress_with_pikepdf(b"junk") == b"junk"


@pytest.mark.parametrize("flate", [True, False])
def test_pikepdf_method_recompresses_flate_and_raw_streams(flate):
    """#35/#36: a STORED (level 0) FlateDecode stream is re-deflated (recompress_flate) and a raw stream gets
    compressed (compress_streams). The source is written with make_stream().write(filter=FlateDecode) and
    stream_decode_level=none, because qpdf silently decodes a hand-made zlib Stream on save (the test would then
    pass for the wrong reason: asserted below by checking the source really is a stored FlateDecode stream)."""
    payload = b"0 0 m 10 10 l S\n" * 4000
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(100, 100))
    stream = pdf.make_stream(payload)
    if flate:
        stream = pdf.make_stream(b"")
        stream.write(zlib.compress(payload, 0), filter=pikepdf.Name.FlateDecode)
    pdf.pages[0].Contents = stream
    buf = io.BytesIO()
    pdf.save(buf, compress_streams=False, stream_decode_level=pikepdf.StreamDecodeLevel.none)
    src = buf.getvalue()
    with pikepdf.open(io.BytesIO(src)) as check:
        contents = check.pages[0].Contents
        assert (contents.get("/Filter") == "/FlateDecode") is flate
        assert len(contents.read_raw_bytes()) >= len(payload)         # really stored, not already deflated
    assert len(C.recompress_with_pikepdf(src)) < len(src) // 10


def test_register_backend_normalises_names_and_env_is_case_insensitive(monkeypatch):
    """#58/#55: ' CaseFake ' registers as 'casefake'; BELEG_RASTER / get_backend match case-insensitively."""
    monkeypatch.setattr(raster, "_FACTORIES", dict(raster._FACTORIES))
    sentinel = object()
    raster.register_backend("  CaseFake ", lambda: sentinel)
    assert raster.get_backend("casefake") is sentinel
    assert raster.get_backend(" CASEFAKE") is sentinel
    monkeypatch.setenv("BELEG_RASTER", "CaseFake")
    assert raster.get_backend() is sentinel


@pytest.mark.parametrize("box", [(10, 10, 10, 500), (10, 10, 500, 10)])
def test_zero_width_or_height_box_is_unusable(box):
    """#66: a zero-area MediaBox is 'unusable' -> Letter (not a 0-wide page)."""
    assert pdfinfo.page_dims(_pdf(MediaBox=pikepdf.Array(list(box)))) == [(612.0, 792.0)]


def test_pdfinfo_accepts_bytearray():
    """#68."""
    data = _pdf(size=(200, 300))
    assert pdfinfo.page_count(bytearray(data)) == 1
    assert pdfinfo.page_dims(bytearray(data)) == [(200.0, 300.0)]


def test_version_matches_pyproject():
    """#84: __version__ and pyproject.toml say the same."""
    import tomllib
    pp = Path(__file__).parent.parent / "pyproject.toml"
    if not pp.exists():
        pytest.skip("pyproject.toml not shipped")
    assert belegtool_compress.__version__ == tomllib.loads(pp.read_text(encoding="utf-8"))["project"]["version"]
