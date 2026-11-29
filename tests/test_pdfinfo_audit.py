# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Page-size fallbacks in pdfinfo: a bad CropBox must fall back to MediaBox."""

import io

import pikepdf

from belegtool_compress.pdfinfo import page_dims


def _pdf(media, crop=None) -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    if media is None:
        del page.obj["/MediaBox"]
    else:
        page.obj["/MediaBox"] = pikepdf.Array(media)
    if crop is not None:
        page.obj["/CropBox"] = pikepdf.Array(crop) if isinstance(crop, list) else crop
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def test_invalid_cropbox_falls_back_to_mediabox():
    # /CropBox 0 is not an array: MediaBox (A4-ish, 595x842) must be used, not Letter.
    data = _pdf([0, 0, 595, 842], crop=0)
    assert page_dims(data) == [(595.0, 842.0)]


def test_non_intersecting_cropbox_falls_back_to_mediabox():
    # CropBox lies entirely outside MediaBox: MediaBox size, not Letter.
    data = _pdf([0, 0, 300, 400], crop=[500, 600, 700, 800])
    assert page_dims(data) == [(300.0, 400.0)]


def test_intersecting_cropbox_is_clipped_to_mediabox():
    data = _pdf([0, 0, 300, 400], crop=[100, 100, 500, 500])
    assert page_dims(data) == [(200.0, 300.0)]


def test_unusable_mediabox_falls_back_to_letter():
    # Only when MediaBox itself is unusable does the Letter default apply.
    data = _pdf([0, 0, 0, 0])
    assert page_dims(data) == [(612.0, 792.0)]
