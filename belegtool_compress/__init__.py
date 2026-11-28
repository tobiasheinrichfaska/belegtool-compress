# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""belegtool_compress - render-based and structural PDF compression with CPU-fairness primitives.

Public surface (``__all__``, documented in the README): ``compress_all_methods``, ``compress_pdf_bytes``,
``CandidateSet``, ``CompressionConfig``, ``DEFAULT_CONFIG``, ``CompressionCancelled``, ``CompressionFailed``,
``reencode_pdf_structure``, ``recompress_with_pikepdf``, ``RasterError`` and the submodules ``raster`` (rasterizer port),
``pdfinfo`` (page count / sizes without rendering), ``pixels`` (pixel budget) and ``cpu`` (CPU-fairness primitives).
"""

from belegtool_compress import cpu, pdfinfo, pixels, raster
from belegtool_compress.raster import RasterError

from belegtool_compress.compress import (  # noqa: F401
    DEFAULT_CONFIG,
    CandidateSet,
    CompressionCancelled,
    CompressionFailed,
    CompressionConfig,
    compress_all_methods,
    compress_pdf_bytes,
    recompress_with_pikepdf,
    reencode_pdf_structure,
)

__version__ = "0.2.0"

__all__ = [
    "compress_all_methods", "compress_pdf_bytes", "CandidateSet", "CompressionConfig", "DEFAULT_CONFIG",
    "CompressionCancelled", "CompressionFailed", "reencode_pdf_structure", "recompress_with_pikepdf",
    "RasterError", "raster", "pdfinfo", "pixels", "cpu", "__version__",
]
