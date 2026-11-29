# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 9 (R9-2): deterministic guards for the mutants that survived the round-9 mutation run (124 mutants of
compress.py / raster.py / cpu.py / pdfinfo.py / pixels.py / __init__.py: 102 killed, 13 real survivors pinned here,
9 equivalent). Each docstring names the mutation it kills. No PyMuPDF needed.

Nine survivors are EQUIVALENT / UNREACHABLE mutants and deliberately have no test:
  * ``CompressionConfig.__post_init__``: ``isinstance(methods, str) or not isinstance(methods, (tuple, list))`` ->
    without the ``str`` clause: a ``str`` is not a tuple/list, so the second clause rejects it anyway.
  * the harness's own no-op arithmetic mutant (``+0`` on a page count below 1000 pages): no observable difference.
  * ``compress_all_methods`` exception branch, ``if method != "pikepdf"`` -> ``if True``: ``recompress_with_pikepdf``
    swallows its own errors and returns the input, so that branch cannot be entered for ``pikepdf``.
  * ``_render_one_page`` final ``raise ValueError`` (unknown method): the public entry points validate the method
    first; the branch is only reachable by calling the private function with ``"pikepdf"``.
  * ``_render_chunk``: ``except CompressionCancelled: pass``-style re-raise: ``_render_one_page`` never raises it
    (cancellation is polled outside the inner ``try``).
  * ``_render_pdf_as_images``: dropping ``rendered.sort(...)``: chunks are contiguous and the futures are consumed
    in chunk order, so the list is already sorted.
  * ``_png_idat``: dropping ``or not idat``: Pillow's PNG always has an IDAT chunk.
  * ``raster`` session ``_check``: the closed-document guard: without it ``self._pdf[index]`` raises ``TypeError``
    inside the ``try`` that wraps it into ``RasterError`` (only the message differs).
  * ``raster`` ``render``: dropping ``img.load()``: pypdfium2's lazy ``frombuffer`` image keeps its buffer alive and
    the later convert/save decodes it without touching any pdfium state, so the lock need not cover it.
"""
import gc
import io
import random
import threading
from types import SimpleNamespace

import pikepdf
import pytest
from PIL import Image

from belegtool_compress import compress as C
from belegtool_compress import cpu, pixels, raster
from synth import make_pdf


def _tiny_pdf(pages: int = 1) -> bytes:
    pdf = pikepdf.Pdf.new()
    for _ in range(pages):
        pdf.add_blank_page(page_size=(50, 50))
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def _big_source(pages: int = 1) -> bytes:
    """A valid PDF that is much larger than ``_tiny_pdf`` (many rectangles per page)."""
    rects = [(i % 500, i % 700, 10, 10, (0.1, 0.2, 0.3)) for i in range(600)]
    return make_pdf(pages=pages, rects=rects)


def _noise_image_pdf() -> bytes:
    """One page that is a single incompressible 1200x1200 grey image: the size of a render depends on the DPI."""
    rng = random.Random(1)
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(595, 842))
    im = pikepdf.Stream(pdf, bytes(rng.randrange(256) for _ in range(1200 * 1200)))
    im.Type, im.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
    im.Width = im.Height = 1200
    im.ColorSpace, im.BitsPerComponent = pikepdf.Name.DeviceGray, 8
    page = pdf.pages[0]
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=im))
    page.Contents = pdf.make_stream(b"q 595 0 0 842 0 0 cm /Im0 Do Q")
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


# --- compress.py ------------------------------------------------------------------------------------

def test_compress_pdf_bytes_honours_its_dpi_argument():
    """Kills: ``_render_pdf_as_images(..., dpi=dpi, ...)`` -> ``dpi=150`` in ``compress_pdf_bytes`` (the public
    ``dpi`` was never observed: every DPI produced the DPI-150 result)."""
    raw = _noise_image_pdf()
    sizes = [len(C.compress_pdf_bytes(raw, dpi=d, method="jpg")) for d in (30, 150, 300)]
    assert sizes[0] < sizes[1] < sizes[2], sizes


def test_compress_pdf_bytes_applies_the_structural_reencode_step(monkeypatch):
    """Kills: ``reencoded = reencode_pdf_structure(rendered)`` -> ``reencoded = rendered`` in ``compress_pdf_bytes``."""
    src, rendered, reencoded = _big_source(), _tiny_pdf(1), _tiny_pdf(1) + b"\n%x"
    assert len(reencoded) < len(src) and reencoded != rendered
    seen = []
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda *a, **k: rendered)
    monkeypatch.setattr(C, "reencode_pdf_structure", lambda data: seen.append(data) or reencoded)
    assert C.compress_pdf_bytes(src, dpi=100, method="jpg") == reencoded
    assert seen == [rendered]


def test_compress_all_methods_applies_the_structural_reencode_step(monkeypatch):
    """Kills: ``result = reencode_pdf_structure(result)`` removed in ``compress_all_methods``."""
    src, rendered, reencoded = _big_source(), _tiny_pdf(1), _tiny_pdf(1) + b"\n%x"
    seen = []
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda *a, **k: rendered)
    monkeypatch.setattr(C, "reencode_pdf_structure", lambda data: seen.append(data) or reencoded)
    result = C.compress_all_methods(src, config=C.CompressionConfig(methods=("jpg",)))
    assert dict(result) == {"jpg": reencoded}
    assert seen == [rendered]


def test_candidate_with_more_pages_than_the_source_is_rejected(monkeypatch):
    """Kills: ``if n_out != n_pages`` -> ``if n_out < n_pages``. A changed page count is never offered, in EITHER
    direction (pdfium may see more pages than pikepdf)."""
    src = _big_source(1)
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda *a, **k: _tiny_pdf(2))
    result = C.compress_all_methods(src, config=C.CompressionConfig(methods=("jpg",)))
    assert dict(result) == {}
    assert "2 statt 1 Seiten" in result.errors["jpg"]


def test_pikepdf_variant_that_loses_pages_is_never_counted_as_failed(monkeypatch):
    """Kills: ``if method != "pikepdf": errors[method] = ...`` -> ``if True`` in the page-count branch. The
    structural method 'never counts as a failure': even a page-losing pikepdf result is just not offered,
    and ``strict=True`` therefore reports "nothing smaller" (``{}``), not ``CompressionFailed``."""
    src = _big_source(2)
    monkeypatch.setattr(C, "recompress_with_pikepdf", lambda data: _tiny_pdf(1))
    result = C.compress_all_methods(src, config=C.CompressionConfig(methods=("pikepdf",)), strict=True)
    assert dict(result) == {} and result.errors == {}


def test_jpeg_quality_color_accepts_up_to_100():
    """Kills: ``("jpeg_quality_color", 1, 100)`` -> ``(..., 1, 95)`` (only ``jpeg_quality`` was probed at 96..100)."""
    for q in (96, 100):
        assert C.CompressionConfig(jpeg_quality_color=q).jpeg_quality_color == q
    with pytest.raises(ValueError):
        C.CompressionConfig(jpeg_quality_color=101)


def test_scaled_dpi_floor_is_one():
    """Kills: ``max(1, int(dpi * scale))`` -> ``max(2, ...)`` in ``_page_scale``: a hugely oversized page scales
    to a sub-1 DPI, which is floored at 1 (not 2)."""
    cfg = C.DEFAULT_CONFIG
    assert C._page_scale(100_000, 10, 100, cfg)[0] == 1   # 100 * 0.0124 = 1.24 -> int -> 1
    assert C._page_scale(100_000, 10, 1, cfg)[0] == 1     # int(0.0124) = 0 -> floored to 1


def test_generic_flate_fallback_stream_is_really_compressed():
    """Kills: ``zlib.compress(flat.tobytes(), 6)`` -> level 0 (stored) in the generic path of ``_image_xobject``
    (an RGBA PNG is neither JPEG nor embeddable as its IDAT)."""
    buf = io.BytesIO()
    Image.new("RGBA", (64, 64), (10, 20, 30, 255)).save(buf, format="PNG")
    pdf = pikepdf.Pdf.new()
    stream, w, h = C._image_xobject(pdf, buf.getvalue())
    assert (w, h) == (64, 64)
    assert stream.Filter == pikepdf.Name.FlateDecode
    assert len(stream.read_bytes()) == 64 * 64 * 3          # the decoded samples are all there ...
    assert len(stream.read_raw_bytes()) < 200                # ... and the stored stream is genuinely deflated


# --- raster.py --------------------------------------------------------------------------------------

def test_page_size_closes_its_pdfium_page_explicitly_under_the_lock():
    """Kills: dropping ``page.close()`` in ``Session.page_size``. Without it the page is closed whenever the GC
    finalizer runs - outside ``PDFIUM_LOCK``, which pdfium (not thread safe) forbids - and may leak until then."""
    events = []

    class PageSpy:
        def __init__(self, page):
            self._page = page

        def get_size(self):
            return self._page.get_size()

        def close(self):
            events.append(("close", raster.PDFIUM_LOCK._busy))
            self._page.close()

    class PdfSpy:
        def __init__(self, pdf):
            self._pdf = pdf

        def __getitem__(self, i):
            return PageSpy(self._pdf[i])

        def __len__(self):
            return len(self._pdf)

        def close(self):
            self._pdf.close()

    with raster.open_pdf(make_pdf(pages=1)) as s:
        real = s._pdf
        s._pdf = PdfSpy(real)
        gc.disable()
        try:
            assert s.page_size(0) == (595.0, 842.0)
            assert events == [("close", True)]       # closed exactly once, synchronously, while the lock was held
        finally:
            gc.enable()
            s._pdf = real


# --- pixels.py --------------------------------------------------------------------------------------

def test_capped_dpi_wrapper_uses_the_page_rect():
    """Kills: ``pixels.capped_dpi(page, dpi)`` -> ``return dpi`` (the public, README-listed wrapper was untested)."""
    huge = SimpleNamespace(rect=SimpleNamespace(width=14400.0, height=14400.0))
    small = SimpleNamespace(rect=SimpleNamespace(width=595.0, height=842.0))
    assert pixels.capped_dpi(small, 150) == 150
    capped = pixels.capped_dpi(huge, 300)
    assert capped == pixels.capped_dpi_for_size(14400.0, 14400.0, 300)
    assert capped < 300


# --- cpu.py -----------------------------------------------------------------------------------------

def test_is_remote_session_env_is_case_insensitive(monkeypatch):
    """Kills: dropping ``.upper()`` of ``SESSIONNAME`` in ``is_remote_session``."""
    monkeypatch.setattr(cpu, "IS_WINDOWS", False)
    monkeypatch.setenv("SESSIONNAME", "rdp-tcp#7")
    assert cpu.is_remote_session() is True


def test_is_remote_session_force_false_overrides_a_remote_environment(monkeypatch):
    """Kills: ``if _force is not None:`` -> ``if _force:`` (``_force=False`` must win over a remote environment)."""
    monkeypatch.setattr(cpu, "IS_WINDOWS", False)
    monkeypatch.setenv("SESSIONNAME", "RDP-Tcp#1")
    assert cpu.is_remote_session() is True
    assert cpu.is_remote_session(_force=False) is False
    assert cpu.is_remote_session(_force=True) is True


def test_windows_thread_priority_call(monkeypatch):
    """Kills: ``_THREAD_PRIORITY_BELOW_NORMAL = -1`` -> another value. The Win32 path is exercised with a fake
    ``ctypes.windll`` on every OS: ``SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_BELOW_NORMAL)``,
    and the Win32 documented value of THREAD_PRIORITY_BELOW_NORMAL is -1."""
    import ctypes
    calls = []
    kernel32 = SimpleNamespace(GetCurrentThread=lambda: 4242,
                               SetThreadPriority=lambda handle, prio: calls.append((handle, prio)) or 1)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel32), raising=False)
    monkeypatch.setattr(cpu, "IS_WINDOWS", True)
    assert cpu._THREAD_PRIORITY_BELOW_NORMAL == -1
    t = threading.Thread(target=cpu.set_current_thread_below_normal)   # own thread: do not mark the test thread
    t.start()
    t.join(30)
    assert calls == [(4242, -1)]
