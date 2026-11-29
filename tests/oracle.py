# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""The optional PyMuPDF oracle: ``from oracle import fitz`` skips the importing test module when it is missing.

``pymupdf`` is the current import name; ``fitz`` is its deprecated alias (older PyMuPDF only knows that one).
PyMuPDF is AGPL/Artifex, not a dependency of the library: ``pip install .[oracle]``."""
import pytest

try:
    import pymupdf as fitz
except ImportError:  # PyMuPDF < 1.24.3, or not installed (-> skip)
    fitz = pytest.importorskip("fitz")

__all__ = ["fitz"]
