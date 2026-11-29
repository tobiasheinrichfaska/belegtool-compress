# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""belegtool_compress - render-based and structural PDF compression with CPU-fairness primitives.

Public surface: ``compress_all_methods``, ``compress_pdf_bytes``, ``CompressionCancelled``,
``CompressionConfig``, ``DEFAULT_CONFIG``, ``PageLimitExceeded``, ``DEFAULT_MAX_PAGES``; helpers live in ``compress``, ``cpu`` and ``pixels``.
"""

from belegtool_compress.compress import (  # noqa: F401
    DEFAULT_CONFIG,
    DEFAULT_MAX_PAGES,
    CompressionCancelled,
    CompressionConfig,
    PageLimitExceeded,
    compress_all_methods,
    compress_pdf_bytes,
    recompress_with_pikepdf,
    reencode_pdf_structure,
)

__version__ = "0.1.0"
