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


def test_cropbox_touching_mediabox_edge_falls_back_to_mediabox():
    # CropBox meets MediaBox only along x=300: zero-width intersection, so MediaBox size is used.
    data = _pdf([0, 0, 300, 400], crop=[300, 0, 500, 400])
    assert page_dims(data) == [(300.0, 400.0)]


def test_reversed_cropbox_is_normalised():
    # [400 500 100 200] is the same rectangle as [100 200 400 500]; clipped to MediaBox -> 200x200.
    data = _pdf([0, 0, 300, 400], crop=[400, 500, 100, 200])
    assert page_dims(data) == [(200.0, 200.0)]


def test_cropbox_inherited_from_pages_node():
    # CropBox lives on the /Pages root node only; the page inherits it and clips MediaBox.
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(300, 400))
    pdf.Root.Pages["/CropBox"] = pikepdf.Array([50, 50, 250, 350])
    assert "/CropBox" not in page.obj
    buf = io.BytesIO()
    pdf.save(buf)
    assert page_dims(buf.getvalue()) == [(200.0, 300.0)]


def test_compress_all_methods_warns_when_dpi_ignored_for_config(monkeypatch, caplog):
    from dataclasses import replace
    import logging

    from belegtool_compress import compress as cpb

    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(300, 400))
    buf = io.BytesIO()
    pdf.save(buf)
    monkeypatch.setattr(cpb, "_render_pdf_as_images", lambda data, **kw: data)
    cfg = replace(cpb.DEFAULT_CONFIG, dpi=77, methods=("jpg",))

    with caplog.at_level(logging.WARNING, logger="belegtool_compress"):
        cpb.compress_all_methods(buf.getvalue(), dpi=200, config=cfg)
    assert any("ignored" in r.getMessage() and "config.dpi=77" in r.getMessage()
               for r in caplog.records if r.levelno == logging.WARNING)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="belegtool_compress"):
        cpb.compress_all_methods(buf.getvalue(), dpi=cpb.DEFAULT_CONFIG.dpi, config=cfg)
    assert not [r for r in caplog.records if "ignored" in r.getMessage()]
