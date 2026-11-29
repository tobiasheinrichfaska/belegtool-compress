# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""page_dims / page_count: rotation, /UserUnit and tolerant handling of unusable input."""

import io

import pikepdf

from belegtool_compress.pdfinfo import page_count, page_dims


def _pdf(pages=1, rotate=None, user_unit=None) -> bytes:
    pdf = pikepdf.new()
    for _ in range(pages):
        page = pdf.add_blank_page(page_size=(595, 842))
        if rotate is not None:
            page.obj["/Rotate"] = rotate
        if user_unit is not None:
            page.obj["/UserUnit"] = user_unit
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def test_rotate_90_swaps_width_and_height():
    assert page_dims(_pdf(rotate=90)) == [(842.0, 595.0)]


def test_rotate_minus_90_swaps_width_and_height():
    assert page_dims(_pdf(rotate=-90)) == [(842.0, 595.0)]


def test_rotate_45_snaps_to_90_and_swaps():
    # 45 rounds to 90 (snap to the nearest quarter turn), so the page is displayed landscape.
    assert page_dims(_pdf(rotate=45)) == [(842.0, 595.0)]


def test_user_unit_2_scales_dimensions():
    assert page_dims(_pdf(user_unit=2)) == [(1190.0, 1684.0)]


def test_page_count_empty_bytes_is_zero():
    assert page_count(b"") == 0


def test_page_count_junk_bytes_is_zero():
    assert page_count(b"junk") == 0


def test_page_count_accepts_bytesio():
    assert page_count(io.BytesIO(_pdf(pages=3))) == 3


def test_page_count_three_pages():
    assert page_count(_pdf(pages=3)) == 3
