# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""max_pages: refuse over-long inputs before any rendering."""
import io

import pikepdf
import pytest

import belegtool_compress as bc
from belegtool_compress import compress as cpb


def _pdf(pages: int) -> bytes:
    pdf = pikepdf.Pdf.new()
    for _ in range(pages):
        pdf.add_blank_page(page_size=(20, 20))
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


@pytest.fixture
def no_render(monkeypatch):
    calls = []

    def fake(input_bytes, **kw):
        calls.append(1)
        return input_bytes

    monkeypatch.setattr(cpb, "_render_pdf_as_images", fake)
    return calls


def test_defaults_and_exports():
    assert bc.DEFAULT_MAX_PAGES == cpb.DEFAULT_MAX_PAGES == 500
    assert issubclass(bc.PageLimitExceeded, ValueError)
    assert bc.CompressionConfig().max_pages == 500


def test_compress_pdf_bytes_over_limit_raises_before_rendering(no_render):
    with pytest.raises(bc.PageLimitExceeded, match="3.*2"):
        bc.compress_pdf_bytes(_pdf(3), max_pages=2)
    assert no_render == []


def test_compress_all_methods_over_limit_raises_before_rendering(no_render):
    cfg = bc.CompressionConfig(max_pages=2)
    with pytest.raises(bc.PageLimitExceeded):
        bc.compress_all_methods(_pdf(3), config=cfg)
    assert no_render == []


def test_exactly_at_limit_passes():
    data = _pdf(2)
    assert bc.compress_pdf_bytes(data, dpi=36, max_pages=2)
    bc.compress_all_methods(data, config=bc.CompressionConfig(max_pages=2, dpi=36))


def test_none_and_raised_limit_allow_it():
    data = _pdf(3)
    assert bc.compress_pdf_bytes(data, dpi=36, max_pages=None)
    assert bc.compress_pdf_bytes(data, dpi=36, max_pages=10)
    bc.compress_all_methods(data, config=bc.CompressionConfig(max_pages=None, dpi=36))
    bc.compress_all_methods(data, config=bc.CompressionConfig(max_pages=3, dpi=36))


# --------------------------------------------------------------------------- fail closed / two-sided guard / validation

def test_unreadable_source_returns_input_without_rendering(no_render, monkeypatch, caplog):
    def boom(data):
        raise OSError("page count unavailable")

    monkeypatch.setattr(cpb, "_strict_page_count", boom)
    data = _pdf(3)
    for max_pages in (500, None):
        with caplog.at_level("WARNING", logger="belegtool_compress"):
            assert bc.compress_pdf_bytes(data, dpi=36, max_pages=max_pages) == data
    assert no_render == []
    assert any("nicht lesbar" in r.getMessage() for r in caplog.records)


def _bloated_pdf(pages: int) -> bytes:
    pdf = pikepdf.Pdf.new()
    for _ in range(pages):
        pdf.add_blank_page(page_size=(20, 20))
    pdf.pages[0].Contents = pdf.make_stream(b"% " + b"x" * 50000 + b"\n")
    buf = io.BytesIO()
    pdf.save(buf, compress_streams=False)
    return buf.getvalue()


def test_output_with_more_pages_than_source_is_rejected(monkeypatch):
    data = _bloated_pdf(3)
    out = _pdf(5)
    assert len(out) < len(data)  # smaller, so only the page-count guard can reject it
    monkeypatch.setattr(cpb, "_render_pdf_as_images", lambda input_bytes, **kw: out)
    assert bc.compress_pdf_bytes(data, dpi=36, max_pages=None) == data


def test_output_with_fewer_pages_than_source_is_rejected(monkeypatch):
    data = _pdf(3)
    monkeypatch.setattr(cpb, "_render_pdf_as_images", lambda input_bytes, **kw: _pdf(2))
    assert bc.compress_pdf_bytes(data, dpi=36, max_pages=None) == data


def test_limit_uses_larger_pdfium_page_count_before_rendering(no_render, monkeypatch):
    class _Doc:
        page_count = 4  # pdfium sees more pages than pikepdf (2)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cpb.raster, "open_pdf", lambda *a, **k: _Doc())
    with pytest.raises(bc.PageLimitExceeded, match="4.*3"):
        bc.compress_pdf_bytes(_pdf(2), dpi=36, max_pages=3)
    assert no_render == []


@pytest.mark.parametrize("bad", [0, -1, True, False, 2.5, "3"])
def test_invalid_max_pages_rejected_at_config_and_call(bad, no_render):
    with pytest.raises(ValueError):
        bc.CompressionConfig(max_pages=bad)
    with pytest.raises(ValueError):
        bc.compress_pdf_bytes(_pdf(2), dpi=36, max_pages=bad)
    assert no_render == []


def test_valid_max_pages_accepted():
    assert bc.CompressionConfig(max_pages=None).max_pages is None
    assert bc.CompressionConfig(max_pages=1).max_pages == 1


class _FakeDoc:
    def __init__(self, n):
        self.page_count = n

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_compress_all_methods_limit_uses_larger_pdfium_count(no_render, monkeypatch):
    monkeypatch.setattr(cpb, "_strict_page_count", lambda data: 2)
    monkeypatch.setattr(cpb.raster, "open_pdf", lambda *a, **k: _FakeDoc(1000))
    with pytest.raises(bc.PageLimitExceeded, match="1000"):
        bc.compress_all_methods(_pdf(2), config=bc.CompressionConfig(max_pages=500))
    assert no_render == []


def test_output_matching_larger_pdfium_count_is_accepted(monkeypatch):
    data = _bloated_pdf(2)
    out = _pdf(3)
    assert len(out) < len(data)
    monkeypatch.setattr(cpb.raster, "open_pdf", lambda *a, **k: _FakeDoc(3))
    monkeypatch.setattr(cpb, "_render_pdf_as_images", lambda input_bytes, **kw: out)
    assert bc.compress_pdf_bytes(data, dpi=36, max_pages=None) != data


def test_max_pages_accepts_integral_and_normalises():
    import numbers

    class MyInt(numbers.Integral):
        def __init__(self, v): self.v = v
        def __int__(self): return self.v
        def __index__(self): return self.v
        def __lt__(self, o): return self.v < int(o)
        def __le__(self, o): return self.v <= int(o)
        def __eq__(self, o): return self.v == int(o)
        def __hash__(self): return hash(self.v)
        def __gt__(self, o): return self.v > int(o)
        def __ge__(self, o): return self.v >= int(o)
        # remaining abstract ops are irrelevant here
        __abs__ = __add__ = __and__ = __ceil__ = __floor__ = __floordiv__ = __invert__ = __lshift__ = \
            __mod__ = __mul__ = __neg__ = __or__ = __pos__ = __pow__ = __radd__ = __rand__ = \
            __rfloordiv__ = __rlshift__ = __rmod__ = __rmul__ = __ror__ = __round__ = __rpow__ = \
            __rrshift__ = __rshift__ = __rtruediv__ = __rxor__ = __truediv__ = __trunc__ = __xor__ = \
            lambda *a: NotImplemented

    values = [MyInt(5)]
    try:
        import numpy as np
        values.append(np.int64(5))
    except ImportError:
        pass
    for v in values:
        cfg = bc.CompressionConfig(max_pages=v)
        assert cfg.max_pages == 5 and type(cfg.max_pages) is int
        assert bc.compress_pdf_bytes(_pdf(2), dpi=36, max_pages=v)
    with pytest.raises(ValueError):
        bc.CompressionConfig(max_pages=MyInt(0))
