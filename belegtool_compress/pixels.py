# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Per-page pixel budget for rasterization (pure; no host imports).

A hostile/oversized MediaBox (up to 200x200 in) would otherwise make the rasterizer allocate GBs.
~64 MP = ~192 MB RGB - far above any legitimate page at compression DPI, so normal renders are
never affected. (The host's preview renderer keeps its own copy of the AREA budget only; the per-side cap below is for
JPEG encoding in the compression path and is intentionally not mirrored there - the preview encodes PNG.)
"""

import logging
import math

logger = logging.getLogger("belegtool_compress")

MAX_RENDER_PIXELS = 64_000_000
# JPEG cannot encode a side above 65500 px (PNG/TIFF can); stay a little below so ceil() rounding never trips it.
MAX_SIDE_PIXELS = 65_000


def capped_dpi_for_size(width_pt: float, height_pt: float, dpi: int) -> int:
    """Clamp ``dpi`` down so a ``width_pt`` x ``height_pt`` page renders within MAX_RENDER_PIXELS."""
    longest = max(width_pt, height_pt)
    if longest > 0 and longest * dpi / 72.0 > MAX_SIDE_PIXELS:
        dpi = max(1, int(MAX_SIDE_PIXELS * 72.0 / longest))
    px = (width_pt * dpi / 72.0) * (height_pt * dpi / 72.0)
    if px <= MAX_RENDER_PIXELS or px <= 0:
        return dpi
    capped = max(1, int(dpi * math.sqrt(MAX_RENDER_PIXELS / px)))
    logger.warning("Übergroße Seite (%.0f×%.0f pt) – DPI von %d auf %d begrenzt.",
                   width_pt, height_pt, dpi, capped)
    return capped


def capped_dpi(page, dpi: int) -> int:
    """Same for an object with ``.rect.width/.height`` (kept for existing callers)."""
    return capped_dpi_for_size(page.rect.width, page.rect.height, dpi)
