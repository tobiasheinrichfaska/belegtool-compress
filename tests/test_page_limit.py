# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""max_pages: refuse over-long inputs before any rendering."""
import io

import pikepdf
import pytest

import belegtool_compress as bc
from belegtool_compress import compress as cpb


def _pdf(pages: int) -> bytes:
    pdf = pikepdf.Pdf.new()
    for _ in range(pages):
        pdf.add_blank_page(page_size=(20, 20))
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


@pytest.fixture
def no_render(monkeypatch):
    calls = []

    def fake(input_bytes, **kw):
        calls.append(1)
        return input_bytes

    monkeypatch.setattr(cpb, "_render_pdf_as_images", fake)
    return calls


def test_defaults_and_exports():
    assert bc.DEFAULT_MAX_PAGES == cpb.DEFAULT_MAX_PAGES == 500
    assert issubclass(bc.PageLimitExceeded, ValueError)
    assert bc.CompressionConfig().max_pages == 500


def test_compress_pdf_bytes_over_limit_raises_before_rendering(no_render):
    with pytest.raises(bc.PageLimitExceeded, match="3.*2"):
        bc.compress_pdf_bytes(_pdf(3), max_pages=2)
    assert no_render == []


def test_compress_all_methods_over_limit_raises_before_rendering(no_render):
    cfg = bc.CompressionConfig(max_pages=2)
    with pytest.raises(bc.PageLimitExceeded):
        bc.compress_all_methods(_pdf(3), config=cfg)
    assert no_render == []


def test_exactly_at_limit_passes():
    data = _pdf(2)
    assert bc.compress_pdf_bytes(data, dpi=36, max_pages=2)
    bc.compress_all_methods(data, config=bc.CompressionConfig(max_pages=2, dpi=36))


def test_none_and_raised_limit_allow_it():
    data = _pdf(3)
    assert bc.compress_pdf_bytes(data, dpi=36, max_pages=None)
    assert bc.compress_pdf_bytes(data, dpi=36, max_pages=10)
    bc.compress_all_methods(data, config=bc.CompressionConfig(max_pages=None, dpi=36))
    bc.compress_all_methods(data, config=bc.CompressionConfig(max_pages=3, dpi=36))
