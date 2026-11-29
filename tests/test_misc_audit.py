# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Unit tests for the pixel budget math, pikepdf fallback and the rasterizer's empty-input error."""

from types import SimpleNamespace

import pytest

from belegtool_compress import pixels, raster
from belegtool_compress.compress import recompress_with_pikepdf


def test_capped_dpi_unchanged_for_normal_page():
    # A4 at 150 DPI is about 2 MP, far below the budget.
    assert pixels.capped_dpi_for_size(595, 842, 150) == 150


def test_capped_dpi_unchanged_at_exact_budget():
    # 8000 x 8000 pt at 72 DPI is exactly MAX_RENDER_PIXELS, which is not "over" the budget.
    assert pixels.capped_dpi_for_size(8000, 8000, 72) == 72


def test_capped_dpi_scales_oversized_page_into_budget():
    width, height, dpi = 14400, 14400, 300
    capped = pixels.capped_dpi_for_size(width, height, dpi)
    assert capped < dpi
    px = (width * capped / 72.0) * (height * capped / 72.0)
    assert px <= pixels.MAX_RENDER_PIXELS


def test_capped_dpi_matches_sqrt_formula():
    width, height, dpi = 14400, 14400, 300
    px = (width * dpi / 72.0) * (height * dpi / 72.0)
    expected = int(dpi * (pixels.MAX_RENDER_PIXELS / px) ** 0.5)
    assert pixels.capped_dpi_for_size(width, height, dpi) == expected


@pytest.mark.parametrize("width, height", [(float("nan"), 800), (595, float("inf")), (0, 842), (-595, 842)])
def test_capped_dpi_returns_dpi_for_invalid_sizes(width, height):
    assert pixels.capped_dpi_for_size(width, height, 150) == 150


def test_capped_dpi_object_variant_uses_rect():
    page = SimpleNamespace(rect=SimpleNamespace(width=14400, height=14400))
    assert pixels.capped_dpi(page, 300) == pixels.capped_dpi_for_size(14400, 14400, 300)


def test_recompress_with_pikepdf_returns_junk_unchanged():
    assert recompress_with_pikepdf(b"junk") == b"junk"


def test_open_pdf_empty_bytes_raises_raster_error():
    with pytest.raises(raster.RasterError):
        raster.open_pdf(b"")
