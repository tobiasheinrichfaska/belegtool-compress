# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""The documented public surface (README "Public API") is exactly what ``__all__`` exports."""
import belegtool_compress as pkg

DOCUMENTED = {
    "compress_all_methods", "compress_pdf_bytes", "CandidateSet", "CompressionConfig", "DEFAULT_CONFIG",
    "CompressionCancelled", "CompressionFailed", "reencode_pdf_structure", "recompress_with_pikepdf",
    "RasterError", "raster", "pdfinfo", "pixels", "cpu",
}


def test_all_lists_the_documented_public_api():
    assert set(pkg.__all__) == DOCUMENTED | {"__version__"}
    assert len(pkg.__all__) == len(set(pkg.__all__))


def test_every_exported_name_resolves():
    for name in pkg.__all__:
        assert hasattr(pkg, name), name


def test_star_import_works():
    ns = {}
    exec("from belegtool_compress import *", ns)
    assert DOCUMENTED <= set(ns)


def test_pdfinfo_and_raster_are_reachable_from_the_package():
    assert callable(pkg.pdfinfo.page_count) and callable(pkg.pdfinfo.page_dims)
    assert callable(pkg.raster.open_pdf) and issubclass(pkg.RasterError, Exception)
    assert pkg.RasterError is pkg.raster.RasterError


def test_the_readme_documents_every_public_name():
    import pathlib
    readme = (pathlib.Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    assert "## Public API" in readme
    for name in DOCUMENTED:
        assert name in readme, name
