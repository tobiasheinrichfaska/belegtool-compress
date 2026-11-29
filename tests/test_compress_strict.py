# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""C-1 (audit 2026-11-28): a FAILED compression must be distinguishable from "nothing smaller".

Default behaviour (``strict=False``) stays: ``{}`` for both. With ``strict=True`` a run in which
every render method errored (or the source is unreadable) raises ``CompressionFailed``; a run
where the methods worked and simply found no gain still returns ``{}``.
"""
import io
import random

import pikepdf
import pytest
from PIL import Image

import belegtool_compress
from belegtool_compress import compress as C
from belegtool_compress import CompressionFailed


def _noisy_pdf(*, userunit_page2=None, password=None) -> bytes:
    pdf = pikepdf.Pdf.new()
    for i in range(2):
        noise = random.Random(i).randbytes(600 * 600 * 3)      # incompressible, no numpy needed
        im = pikepdf.Stream(pdf, Image.frombytes("RGB", (600, 600), noise).tobytes())
        im.Type = pikepdf.Name.XObject
        im.Subtype = pikepdf.Name.Image
        im.Width = 600
        im.Height = 600
        im.ColorSpace = pikepdf.Name.DeviceRGB
        im.BitsPerComponent = 8
        pg = pikepdf.Dictionary(
            Type=pikepdf.Name.Page, MediaBox=[0, 0, 600, 800],
            Contents=pdf.make_stream(b"q 600 0 0 600 0 100 cm /Im0 Do Q"),
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=im)))
        if i == 1 and userunit_page2:
            pg.UserUnit = userunit_page2
        pdf.pages.append(pikepdf.Page(pg))
    out = io.BytesIO()
    enc = pikepdf.Encryption(user=password, owner="o") if password else None
    pdf.save(out, encryption=enc)
    return out.getvalue()


def _blank_pdf() -> bytes:
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def test_exception_is_exported():
    assert issubclass(CompressionFailed, RuntimeError)
    assert belegtool_compress.CompressionFailed is C.CompressionFailed


def test_sanity_noisy_pdf_compresses():
    assert C.compress_all_methods(_noisy_pdf(), dpi=100)


def test_failed_page_default_still_returns_empty():
    assert C.compress_all_methods(_noisy_pdf(userunit_page2=1e7), dpi=100) == {}


def test_failed_page_strict_raises():
    with pytest.raises(CompressionFailed):
        C.compress_all_methods(_noisy_pdf(userunit_page2=1e7), dpi=100, strict=True)


def test_unreadable_source_default_empty_strict_raises():
    enc = _noisy_pdf(password="secret")
    assert C.compress_all_methods(enc, dpi=100) == {}
    with pytest.raises(CompressionFailed):
        C.compress_all_methods(enc, dpi=100, strict=True)
    with pytest.raises(CompressionFailed):
        C.compress_all_methods(b"not a pdf", dpi=100, strict=True)


def test_genuinely_incompressible_returns_empty_even_when_strict():
    data = _blank_pdf()
    cfg = C.CompressionConfig(methods=("jpg", "jpg_color", "png"))  # pikepdf can still shave a blank PDF
    assert C.compress_all_methods(data, dpi=100, config=cfg) == {}
    assert C.compress_all_methods(data, dpi=100, config=cfg, strict=True) == {}


def test_partial_failure_is_a_normal_result(monkeypatch):
    """One method erroring while another produced a candidate is NOT a failure."""
    data = _noisy_pdf()
    real = C._render_pdf_as_images

    def flaky(input_bytes, dpi, method, config, cancel, **kw):
        if method == "png":
            raise RuntimeError("boom")
        return real(input_bytes, dpi=dpi, method=method, config=config, cancel=cancel, **kw)

    monkeypatch.setattr(C, "_render_pdf_as_images", flaky)
    res = C.compress_all_methods(data, dpi=100, strict=True)
    assert "jpg" in res and "png" not in res


def test_cancellation_is_not_a_failure():
    with pytest.raises(C.CompressionCancelled):
        C.compress_all_methods(_noisy_pdf(), dpi=100, strict=True, cancel=lambda: True)


# --- C-2: BELEG_WORKERS parsing ------------------------------------------------

@pytest.mark.parametrize("val", ["²", "٣", "①", "1.5", "-2", "abc", "0", ""])
def test_worker_count_ignores_invalid_override(val):
    from belegtool_compress.cpu import worker_count
    n = worker_count(env={"BELEG_WORKERS": val}, cpu_count=8, remote=False)
    assert n == 4  # fell back to the computed default (cap local)


def test_worker_count_valid_override():
    from belegtool_compress.cpu import worker_count
    assert worker_count(env={"BELEG_WORKERS": " 3 "}, cpu_count=8, remote=False) == 3


# --- C-3: pool path cancels siblings on a non-cancel error ---------------------

def test_pool_path_cancels_siblings_on_chunk_error(monkeypatch):
    cancelled = []

    import concurrent.futures

    class Fut(concurrent.futures.Future):
        def __init__(self, i):
            super().__init__()
            self.i = i
            self.set_result([])  # real Future (the code waits on the futures after cancelling)

        def result(self):
            if self.i == 0:
                raise RuntimeError("chunk failed")
            return []

        def cancel(self):
            cancelled.append(self.i)

    class Pool:
        n = 0

        def submit(self, *a, **k):
            f = Fut(Pool.n)
            Pool.n += 1
            return f

    monkeypatch.setattr(C, "_get_compress_pool", lambda: Pool())
    monkeypatch.setattr(C.cpu, "worker_count", lambda: 3)
    monkeypatch.setattr(C, "_PARALLEL_MIN_PAGES", 1)
    monkeypatch.setattr(C.raster, "open_pdf", lambda *a, **k: _FakeDoc())
    with pytest.raises(RuntimeError):
        C._render_pdf_as_images(b"x", dpi=100, method="jpg")
    assert {1, 2} <= set(cancelled)


class _FakeDoc:
    page_count = 9

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
