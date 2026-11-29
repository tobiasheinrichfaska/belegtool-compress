# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 8 (R8-2): deterministic guards for the mutants that survived the round-8 mutation run
(each docstring names the mutation it kills). No PyMuPDF needed.

Three further survivors are EQUIVALENT mutants and deliberately have no test:
  * ``workers = min(worker_count(), max(1, n_pages))`` -> ``worker_count()``: the pool path only runs for
    ``n_pages >= _PARALLEL_MIN_PAGES`` (50) and ``_contiguous_chunks`` never makes more chunks than pages,
    so the cap is redundant (it only documents the intent).
  * ``_png_idat``: dropping the 8-byte PNG signature check: the function is only called after Pillow identified
    ``fmt == "PNG"`` from the very same bytes, so the signature is always present.
  * ``_png_idat``: dropping the ``break`` on IEND: our own encoder writes nothing after IEND, and any
    trailing chunk would be ignored by the loop's type dispatch anyway.
"""
import io
import logging
import math
from pathlib import Path

import pikepdf
import pytest
from PIL import Image

from belegtool_compress import compress as C
from belegtool_compress import cpu, pdfinfo, pixels, raster
from synth import make_pdf

DATA = Path(__file__).parent / "data"


# --- compress.py ------------------------------------------------------------------------------------

def test_compress_pool_threads_are_marked_background():
    """Kills: dropping ``initializer=cpu.set_current_thread_below_normal`` of the compress pool (the library's
    fairness promise; the marker is visible on every OS, only the OS priority is Windows-specific)."""
    assert C._get_compress_pool().submit(cpu.is_background_thread).result(timeout=30) is True
    assert cpu.is_background_thread() is False  # the test thread itself is foreground


def test_one_bit_image_becomes_device_gray():
    """Kills: dropping ``"1"`` from the greyscale mode tuple of ``_image_xobject`` (1-bit came out DeviceRGB)."""
    buf = io.BytesIO()
    Image.new("1", (16, 8), 1).save(buf, format="PNG")
    pdf = pikepdf.Pdf.new()
    stream, w, h = C._image_xobject(pdf, buf.getvalue())
    assert (w, h) == (16, 8)
    assert stream.ColorSpace == pikepdf.Name.DeviceGray
    assert stream.BitsPerComponent == 8
    assert len(stream.read_bytes()) == 16 * 8  # one 8-bit grey sample per pixel


def test_zero_page_source_is_returned_unchanged(monkeypatch):
    """Kills: ``n_in == 0 or ...`` -> ``n_in < 0 or ...``. A source that counts 0 pages must never be replaced
    by a (smaller) re-encoded document. (Unreachable for real files - pdfium refuses 0-page documents - hence
    the injected counts.)"""
    src = b"%PDF-1.4\n" + b"x" * 200
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda *a, **k: b"rendered")
    monkeypatch.setattr(C, "reencode_pdf_structure", lambda data: b"tiny")
    monkeypatch.setattr(C, "_strict_page_count", lambda data: 0)
    assert C.compress_pdf_bytes(src, dpi=100, method="jpg") == src


# --- raster.py --------------------------------------------------------------------------------------

def test_a_pdf_only_pdfium_opens_still_renders_without_pikepdf():
    """Kills: ``except Exception: units = ()`` -> ``raise`` in ``raster._user_units``. The fixture (a 937-byte
    object-stream PDF, found by byte-fuzzing) is rejected by pikepdf but opened by pdfium; the UserUnit
    lookup must degrade to 'no units' instead of failing the whole open."""
    raw = (DATA / "pdfium_only_objstm.pdf").read_bytes()
    with pytest.raises(pikepdf.PdfError):  # precondition: the pikepdf pre-scan really fails on it
        with pikepdf.open(io.BytesIO(raw), suppress_warnings=True):
            pass
    assert raster._user_units(raw) == ()
    with raster.open_pdf(raw) as s:
        assert s.page_size(0) == (595.0, 842.0)
        assert s.render(0, 36).size == (298, 421)
    assert pdfinfo.page_dims(raw) == []  # documented: pdfinfo cannot read it, the rasterizer can


def test_user_unit_cache_keeps_four_documents(monkeypatch):
    """Kills: ``_UU_MAX = 4`` -> 1 (capacity). Four distinct documents stay cached (no second pikepdf parse);
    a fifth evicts the oldest."""
    docs = [make_pdf([{"userunit": 2.0}], size=(300 + i, 400)) for i in range(5)]
    opened = []
    real_open = pikepdf.open

    def counting_open(*a, **k):
        opened.append(1)
        return real_open(*a, **k)

    monkeypatch.setattr(pikepdf, "open", counting_open)
    with raster._UU_LOCK:
        raster._UU_CACHE.clear()
    for d in docs[:4]:
        assert raster._user_units(d) == (2.0,)
    assert len(opened) == 4
    for d in docs[:4]:
        raster._user_units(d)
    assert len(opened) == 4, "four distinct documents must all stay cached"
    raster._user_units(docs[4])
    assert len(opened) == 5
    raster._user_units(docs[0])  # evicted by the fifth -> parsed again
    assert len(opened) == 6
    with raster._UU_LOCK:
        raster._UU_CACHE.clear()


# --- pixels.py --------------------------------------------------------------------------------------

def test_area_cap_never_exceeds_the_pixel_budget():
    """Kills: ``int(...)`` -> ``round(...)`` in the area cap (e.g. 595x842 pt at 814 dpi rounds UP to 64.03 MP)."""
    violations = []
    for dpi in range(100, 1200, 7):
        for w, h in ((595, 842), (842, 595), (1000, 1000), (3000, 2000), (300, 300)):
            c = pixels.capped_dpi_for_size(w, h, dpi)
            px = (w * c / 72) * (h * c / 72)
            if px > pixels.MAX_RENDER_PIXELS:
                violations.append((w, h, dpi, c, px))
    assert violations == []


def test_side_cap_never_exceeds_the_side_limit():
    """Kills: ``int(...)`` -> ``round(...)`` in the per-side cap (70000 pt at 72 dpi rounds up to 65138 px)."""
    violations = []
    for length in range(70000, 400000, 997):
        c = pixels.capped_dpi_for_size(length, 100, 72)
        if length * c / 72 > pixels.MAX_SIDE_PIXELS:
            violations.append((length, c))
    assert violations == []
    assert pixels.capped_dpi_for_size(70000, 100, 72) == 66  # floor(65000 * 72 / 70000)


def test_area_cap_floors_not_rounds():
    """Exact boundary for the area cap: the floor of the real-valued answer, never above it."""
    c = pixels.capped_dpi_for_size(595, 842, 814)
    exact = 814 * math.sqrt(pixels.MAX_RENDER_PIXELS / ((595 * 814 / 72) * (842 * 814 / 72)))
    assert c == math.floor(exact) and c <= exact


def test_lowered_dpi_is_logged_as_a_warning(caplog):
    """Kills: ``logger.warning`` -> ``logger.debug`` (README: the DPI is lowered 'with a log line')."""
    with caplog.at_level(logging.DEBUG, logger="belegtool_compress"):
        c = pixels.capped_dpi_for_size(5000, 5000, 300)
    assert c < 300
    recs = [r for r in caplog.records if r.name == "belegtool_compress"]
    assert recs and recs[-1].levelno == logging.WARNING
    assert "300" in recs[-1].getMessage() and str(c) in recs[-1].getMessage()
