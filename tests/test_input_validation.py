# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Programmer errors fail fast (R5-4); unreadable input never makes compress_pdf_bytes raise (R5-3)."""
import io

import pikepdf
import pytest

from belegtool_compress import compress as C
from belegtool_compress import raster


def _pdf(pages=2, size=(200, 200)) -> bytes:
    pdf = pikepdf.Pdf.new()
    for _ in range(pages):
        pdf.add_blank_page(page_size=size)
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


@pytest.fixture
def no_raster(monkeypatch):
    """Fail the test if anything tries to open the rasterizer (validation must come first)."""
    calls = []

    def spy(*a, **k):
        calls.append(a)
        raise AssertionError("raster.open_pdf must not be reached")

    monkeypatch.setattr(raster, "open_pdf", spy)
    return calls


def test_compress_all_methods_rejects_an_unknown_method_before_any_work(no_raster):
    with pytest.raises(ValueError, match="bogus"):
        C.compress_all_methods(_pdf(), config=C.CompressionConfig(methods=("jpg", "bogus")))
    assert no_raster == []


@pytest.mark.parametrize("dpi", [0, -1, -150])
def test_compress_all_methods_rejects_a_non_positive_dpi(dpi, no_raster):
    with pytest.raises(ValueError, match="dpi"):
        C.compress_all_methods(_pdf(), dpi=dpi)
    assert no_raster == []


def test_validation_precedes_the_unreadable_source_handling():
    # even for garbage input the programmer error is reported (not swallowed as "source unreadable")
    with pytest.raises(ValueError):
        C.compress_all_methods(b"garbage", dpi=0)
    with pytest.raises(ValueError):
        C.compress_all_methods(b"garbage", config=C.CompressionConfig(methods=("nope",)))


def test_compress_all_methods_still_accepts_all_documented_methods():
    assert isinstance(C.compress_all_methods(_pdf(1), config=C.CompressionConfig(
        methods=("jpg", "jpg_color", "png", "pikepdf"))), dict)


@pytest.mark.parametrize("method", ["bogus", "", "pikepdf", None])
def test_compress_pdf_bytes_rejects_a_non_render_method(method, no_raster):
    with pytest.raises(ValueError):
        C.compress_pdf_bytes(_pdf(), method=method)
    assert no_raster == []


@pytest.mark.parametrize("dpi", [0, -1])
def test_compress_pdf_bytes_rejects_a_non_positive_dpi(dpi, no_raster):
    with pytest.raises(ValueError, match="dpi"):
        C.compress_pdf_bytes(_pdf(), dpi=dpi)
    assert no_raster == []


def test_compress_pdf_bytes_accepts_the_render_methods():
    data = _pdf(1)
    for m in ("jpg", "jpg_color", "png"):
        assert isinstance(C.compress_pdf_bytes(data, dpi=72, method=m), bytes)


def _encrypted_pdf() -> bytes:
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    out = io.BytesIO()
    pdf.save(out, encryption=pikepdf.Encryption(user="secret", owner="owner"))
    return out.getvalue()


def _zero_page_pdf() -> bytes:
    out = io.BytesIO()
    pikepdf.Pdf.new().save(out)
    return out.getvalue()


@pytest.mark.parametrize("data", [b"", b"not a pdf", _zero_page_pdf(), _encrypted_pdf()],
                         ids=["empty", "garbage", "zero-pages", "password"])
def test_compress_pdf_bytes_returns_unreadable_input_unchanged(data):
    # docstring promise: "at most the same size back" - a RasterError must not escape
    assert C.compress_pdf_bytes(data, dpi=72, method="jpg") == data


def test_compress_pdf_bytes_raster_error_is_swallowed_with_a_warning(monkeypatch, caplog):
    def boom(*a, **k):
        raise raster.RasterError("kaputt")

    monkeypatch.setattr(C, "_render_pdf_as_images", boom)
    data = _pdf(1)
    with caplog.at_level("WARNING", logger="belegtool_compress"):
        assert C.compress_pdf_bytes(data) == data
    assert any("kaputt" in r.getMessage() for r in caplog.records)


def test_compress_pdf_bytes_non_bytes_is_still_a_programmer_error():
    with pytest.raises(TypeError):
        C.compress_pdf_bytes("not bytes")
