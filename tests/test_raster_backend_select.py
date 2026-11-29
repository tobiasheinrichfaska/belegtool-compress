# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""An unknown BELEG_RASTER falls back to pdfium and warns ONCE (not on every open_pdf)."""
import io
import logging

import pikepdf

from belegtool_compress import cpu, raster


def _pdf():
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(100, 100))
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def _warnings(caplog):
    return [r for r in caplog.records if "Raster-Backend" in r.getMessage()]


def test_unknown_backend_warns_once_per_name(monkeypatch, caplog):
    cpu._WARNED_OVERRIDES.clear()
    monkeypatch.setenv("BELEG_RASTER", "nonsense")
    data = _pdf()
    with caplog.at_level(logging.WARNING, logger="belegtool_compress"):
        for _ in range(5):
            with raster.open_pdf(data) as doc:      # falls back to pdfium and works
                assert doc.page_count == 1
        assert len(_warnings(caplog)) == 1
        assert "nonsense" in _warnings(caplog)[0].getMessage()
        monkeypatch.setenv("BELEG_RASTER", "other")
        raster.get_backend()
        raster.get_backend()
        assert len(_warnings(caplog)) == 2


def test_known_backend_does_not_warn(monkeypatch, caplog):
    cpu._WARNED_OVERRIDES.clear()
    monkeypatch.delenv("BELEG_RASTER", raising=False)
    with caplog.at_level(logging.WARNING, logger="belegtool_compress"):
        raster.get_backend()
        raster.get_backend("pdfium")
    assert _warnings(caplog) == []
