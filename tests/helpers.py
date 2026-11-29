# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Test helper: a self-contained, compressible sample PDF (no external fixtures)."""

import io

import pytest
from PIL import Image

# PyMuPDF is optional (dev extra only). Guarded so that importing this helper never skips
# a whole test module; only callers of create_valid_pdf() are skipped without it.
try:
    import fitz
except ImportError:
    fitz = None


def create_valid_pdf(pages=1) -> bytes:
    """`pages` pages, each a large high-quality JPEG gradient, so lossy re-rendering at a
    lower DPI/quality produces a clearly smaller result. Needs PyMuPDF: skips the calling
    test (not the module) when it is not installed."""
    if fitz is None:
        pytest.skip("PyMuPDF (fitz) not installed: create_valid_pdf needs it")
    doc = fitz.open()
    img = Image.new("RGB", (1240, 1754))
    px = img.load()
    for y in range(0, 1754):
        for x in range(0, 1240):
            px[x, y] = ((x * 255) // 1240, (y * 255) // 1754, ((x + y) * 7) % 256)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=98)
    for _ in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_image(fitz.Rect(0, 0, 595, 842), stream=buf.getvalue())
    data = doc.tobytes(deflate=True)
    doc.close()
    return data
