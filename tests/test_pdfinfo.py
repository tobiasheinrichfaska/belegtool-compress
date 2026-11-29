# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""pdfinfo.page_dims / page_count: pure pikepdf geometry, no rendering (round-3 R3-1: 9/9 mutants survived)."""
import io

import pikepdf
import pytest

from belegtool_compress import pdfinfo


def _pdf(box=(0, 0, 100, 200), **attrs) -> bytes:
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(100, 200))
    page = pdf.pages[0].obj
    if box is None:
        del page["/MediaBox"]
    else:
        page["/MediaBox"] = pikepdf.Array(list(box))
    for k, v in attrs.items():
        page["/" + k] = v
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def _dims(data):
    return pdfinfo.page_dims(data)[0]


def test_plain_page():
    assert _dims(_pdf()) == (100, 200)
    assert pdfinfo.page_count(_pdf()) == 1
    assert pdfinfo.page_count(b"") == 0 and pdfinfo.page_count(b"junk") == 0
    assert pdfinfo.page_dims(b"junk") == []


@pytest.mark.parametrize("rot, swapped", [
    (0, False), (90, True), (180, False), (270, True), (360, False), (450, True),
    (-90, True), (-180, False),
    # a non-multiple of 90 is TRUNCATED like pdfium does (int(rot / 90) % 4), so the placeholder aspect
    # that page_dims reports matches the page the rasterizer really draws (R5-7)
    (44, False), (45, False), (85, False), (89, False), (100, True), (135, True), (179, True),
    (-45, False), (-100, True), (-135, True),
])
def test_rotate_swaps_and_truncates_like_pdfium(rot, swapped):
    assert _dims(_pdf(Rotate=rot)) == ((200, 100) if swapped else (100, 200))


def test_userunit_scales():
    assert _dims(_pdf(UserUnit=2)) == (200, 400)
    assert _dims(_pdf(UserUnit=0)) == (100, 200)       # non-positive is ignored


def test_cropbox_is_clipped_to_mediabox():
    data = _pdf(box=(0, 0, 200, 300), CropBox=pikepdf.Array([-50, -50, 100, 120]))
    assert _dims(data) == (100, 120)


def test_cropbox_smaller_than_mediabox_wins():
    assert _dims(_pdf(box=(0, 0, 200, 300), CropBox=pikepdf.Array([10, 20, 60, 90]))) == (50, 70)


def test_missing_or_empty_box_is_letter():
    assert _dims(_pdf(box=None)) == (612, 792)
    assert _dims(_pdf(box=(0, 0, 0, 0))) == (612, 792)


def test_absurd_box_is_unusable():
    assert _dims(_pdf(box=(0, 0, 1e10, 1e10))) == (612, 792)


def test_reversed_box_is_normalised():
    assert _dims(_pdf(box=(200, 300, 0, 0))) == (200, 300)


def test_attributes_are_inherited_from_the_page_tree():
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(100, 200))
    del pdf.pages[0].obj["/MediaBox"]
    pdf.Root.Pages["/MediaBox"] = pikepdf.Array([0, 0, 300, 400])
    pdf.Root.Pages["/Rotate"] = 90
    out = io.BytesIO()
    pdf.save(out)
    assert _dims(out.getvalue()) == (400, 300)


@pytest.mark.parametrize("crop", [[0, 0, 0, 0], [10, 10, 10, 90], [50, 20, 50, 20]])
def test_empty_cropbox_means_the_mediabox(crop):
    """R6-6: pdfium treats an EMPTY CropBox as absent and draws the MediaBox; pdfinfo used to report US Letter."""
    data = _pdf(box=(0, 0, 300, 100), CropBox=pikepdf.Array(crop))
    assert _dims(data) == (300.0, 100.0)
    import pypdfium2
    assert pypdfium2.PdfDocument(data)[0].get_size() == (300.0, 100.0)


def test_absurd_cropbox_means_the_mediabox():
    assert _dims(_pdf(box=(0, 0, 300, 100), CropBox=pikepdf.Array([0, 0, 1e12, 1e12]))) == (300.0, 100.0)


def test_disjoint_cropbox_keeps_the_letter_fallback():
    """A CropBox that does not overlap the MediaBox leaves nothing drawable (pdfium: 0 x 0, render error): MuPDF's Letter stays."""
    assert _dims(_pdf(box=(0, 0, 300, 100), CropBox=pikepdf.Array([400, 400, 900, 900]))) == (612.0, 792.0)


def test_unusable_mediabox_is_still_letter():
    assert _dims(_pdf(box=(0, 0, 0, 0))) == (612.0, 792.0)
