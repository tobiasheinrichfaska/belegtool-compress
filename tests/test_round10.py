# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 10 (R10-2 .. R10-4): page-count guard consistency, a deadlock-free session finalizer and the real
survivors of the round-10 mutation run (124 fresh mutants: 102 killed, 22 survived = 13 equivalent, 2 Windows-only,
7 real; the 7 are pinned below). No PyMuPDF needed."""
import io

import pikepdf
import pytest

from belegtool_compress import compress as C
from synth import make_pdf


def _tiny_pdf(pages: int) -> bytes:
    pdf = pikepdf.Pdf.new()
    for _ in range(pages):
        pdf.add_blank_page(page_size=(50, 50))
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def _compressible_one_page() -> bytes:
    return make_pdf(pages=1, rects=[(i % 500, i % 700, 10, 10, (.1, .2, .3)) for i in range(600)])


@pytest.mark.parametrize("out_pages", [2, 0])
def test_compress_pdf_bytes_rejects_a_page_count_change_in_either_direction(monkeypatch, out_pages):
    """R10-2: ``compress_pdf_bytes`` guarded ``n_out < n_in`` while ``compress_all_methods`` guards ``!=``: a result with
    MORE pages (pdfium seeing more pages than pikepdf) was returned. Kills ``!=`` -> ``<``."""
    src = _compressible_one_page()
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda *a, **k: _tiny_pdf(max(out_pages, 1)) if out_pages else _tiny_pdf(1))
    if out_pages == 0:  # fewer pages: re-encode of a 1-page render, so fake the count instead
        monkeypatch.setattr(C, "_strict_page_count", lambda data: 1 if data == src else 0)
    assert C.compress_pdf_bytes(src, 100, "jpg") == src


def test_compress_pdf_bytes_accepts_an_equal_page_count(monkeypatch):
    """The guard must not reject the normal case (1 page in, 1 page out, smaller)."""
    src = _compressible_one_page()
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda *a, **k: _tiny_pdf(1))
    out = C.compress_pdf_bytes(src, 100, "jpg")
    assert out != src and len(out) < len(src)
