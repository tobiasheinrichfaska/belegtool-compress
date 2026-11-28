# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 6 (R6-1/2/3): CompressionConfig validation, config.dpi as the default, dpi validation."""
import dataclasses
import io

import pikepdf
import pytest

from belegtool_compress import compress as C


def _pdf() -> bytes:
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


@pytest.mark.parametrize("kw", [
    {"max_long_edge_pt": 0}, {"max_long_edge_pt": -5.0}, {"max_long_edge_pt": float("nan")},
    {"max_long_edge_pt": float("inf")}, {"max_long_edge_pt": "1240"}, {"max_long_edge_pt": True},
    {"max_width_pt": 0}, {"max_width_pt": -1}, {"max_width_pt": float("nan")}, {"max_width_pt": float("inf")},
    {"jpeg_quality": 0}, {"jpeg_quality": 101}, {"jpeg_quality": 500}, {"jpeg_quality": 60.5}, {"jpeg_quality": True},
    {"jpeg_quality_color": 0}, {"jpeg_quality_color": 101}, {"png_compress_level": 99}, {"png_compress_level": -2},
    {"colorspace": "cmyk"}, {"colorspace": "RGB"}, {"colorspace": None},
    {"methods": "jpg"}, {"methods": None}, {"methods": ("jpg", "bogus")}, {"methods": 5},
    {"dpi": 0}, {"dpi": float("inf")}, {"dpi": True}, {"dpi": "150"},
])
def test_invalid_config_fails_fast(kw):
    """Degenerate values used to produce a 0-point MediaBox / per-character method names: ValueError at construction."""
    with pytest.raises(ValueError):
        C.CompressionConfig(**kw)


def test_valid_configs_still_construct():
    assert C.CompressionConfig() == C.DEFAULT_CONFIG
    C.CompressionConfig(max_long_edge_pt=None, max_width_pt=595, colorspace="rgb", jpeg_quality=100, jpeg_quality_color=1,
                        png_compress_level=-1, methods=())
    C.CompressionConfig(max_long_edge_pt=1e9, dpi=72.5)
    cfg = C.CompressionConfig(methods=["jpg", "pikepdf"])        # a list is accepted and normalised (frozen => hashable)
    assert cfg.methods == ("jpg", "pikepdf") and isinstance(hash(cfg), int)


def test_replace_keeps_working_like_the_host_does():
    """The host builds its config as dataclasses.replace(DEFAULT_CONFIG, methods=("pikepdf",)); replace() re-validates."""
    cfg = dataclasses.replace(C.DEFAULT_CONFIG, methods=("pikepdf",))
    assert cfg.methods == ("pikepdf",)
    with pytest.raises(ValueError):
        dataclasses.replace(C.DEFAULT_CONFIG, max_long_edge_pt=0)


def test_config_dpi_is_the_default_and_explicit_dpi_wins(monkeypatch):
    seen = []
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda b, dpi, **k: seen.append(dpi) or b)
    monkeypatch.setattr(C, "reencode_pdf_structure", lambda b: b)
    data = _pdf()
    C.compress_all_methods(data, config=C.CompressionConfig(dpi=50, methods=("jpg",)))
    C.compress_all_methods(data, dpi=72, config=C.CompressionConfig(dpi=50, methods=("jpg",)))
    C.compress_all_methods(data, config=C.CompressionConfig(methods=("jpg",)))
    assert seen == [50, 72, 150]


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan"), 0, -1, True, "150", None, 10 ** 400])
def test_dpi_must_be_finite_positive_number(bad):
    data = _pdf()
    with pytest.raises(ValueError):          # bool is refused too
        C.compress_pdf_bytes(data, dpi=bad)
    if bad is not None:                      # None means "use config.dpi" for compress_all_methods
        with pytest.raises(ValueError):
            C.compress_all_methods(data, dpi=bad)


def test_numpy_dpi_is_accepted():
    np = pytest.importorskip("numpy")
    C._check_dpi(np.int64(150))
    C._check_dpi(np.float64(72.5))
    C._check_dpi(10 ** 30)


def test_fractional_dpi_is_kept_on_unscaled_pages():
    """An unscaled page renders at the stated (possibly fractional) DPI, not at int(dpi)."""
    assert C._page_scale(595, 842, 72.5, C.DEFAULT_CONFIG)[0] == 72.5
