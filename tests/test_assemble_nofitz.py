# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Image -> PDF helpers and the compress_all_methods entry point that need no PyMuPDF
(fitz) at all, so they are kept out of test_assemble_images.py, whose module-level
importorskip("fitz") would hide them. Only pikepdf and the package itself are used here."""

import io

import pikepdf

from belegtool_compress import compress as cmp


def test_render_pdf_as_images_keeps_pages_and_clamped_sizes():
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(595, 842))
    pdf.add_blank_page(page_size=(842, 595))  # wider than max_width_pt -> scaled to 595 wide
    buf = io.BytesIO()
    pdf.save(buf)
    for method in ("jpg", "jpg_color", "png"):
        out = cmp._render_pdf_as_images(buf.getvalue(), dpi=72, method=method)
        with pikepdf.open(io.BytesIO(out)) as p:
            assert len(p.pages) == 2
            w1 = float(p.pages[1].MediaBox[2]) - float(p.pages[1].MediaBox[0])
            h1 = float(p.pages[1].MediaBox[3]) - float(p.pages[1].MediaBox[1])
        assert abs(w1 - 595.0) <= 0.01
        assert abs(h1 - 595.0 * 595 / 842) <= 0.01


def test_compress_all_methods_survives_garbage_and_empty():
    assert cmp.compress_all_methods(b"not a pdf") == {}
    pdf = pikepdf.Pdf.new()
    buf = io.BytesIO()
    pdf.save(buf)
    res = cmp.compress_all_methods(buf.getvalue())
    assert res == {}
