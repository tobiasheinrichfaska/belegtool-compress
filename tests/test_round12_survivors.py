# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 12, R12-4: the real survivors of the round-12 mutation run (fresh operator families: dropped keyword,
``or`` operand, swapped literal, narrowed ``except``, ``suppress_warnings``). Each test fails on its mutant.

Equivalent mutants, deliberately WITHOUT a test (29): the private default ``method="jpg"`` of ``_render_pdf_as_images``
(every caller passes it); ``"RGB"`` -> ``"RGBx"`` for ``pil_mode`` (only compared with ``"L"``); ``_png_idat`` returning None
for a non-PNG signature (None anyway); mode ``"PA"`` (never produced by our encoders); ``rendered.sort()`` (indices are unique);
``workers == 1`` with >= 50 pages rendering via the pool instead of inline (identical output); the warn-once key / message text;
``ValueError`` for ``RasterError`` in the budget check (re-wrapped by the outer ``except``); pypdfium2 defaults (``rotation=0``,
``grayscale=False``, ``draw_annots=True``); the epoch decrement (only compared for equality); dropping ``suppress_warnings=True``
(pikepdf's default is True); the non-RGB bitmap branch (``to_pil`` always gives RGB); unused ``MEMORYSTATUSEX`` field names
(Windows only); commutative ``min``/``max`` argument swaps; ``ascii`` for ``/proc/meminfo``; ``int()`` of a ctypes ulonglong
attribute; ``px <= 0`` (implied by ``px <= MAX_RENDER_PIXELS``)."""
import io
import logging
import sys
import warnings

import pytest
from PIL import Image
import pikepdf
from belegtool_compress import raster, compress as C, cpu
from synth import make_pdf


def test_compress_pool_is_sized_by_worker_count(monkeypatch):           # mut 26 (drop max_workers=)
    monkeypatch.setattr(C, "_compress_pool", None)
    monkeypatch.setattr(cpu, "worker_count", lambda **k: 3)
    pool = C._get_compress_pool()
    try:
        assert pool._max_workers == 3
    finally:
        pool.shutdown(wait=False)


def _doc_with(monkeypatch, exc):
    s = raster.open_pdf(make_pdf(pages=1), background=True)
    class P:
        def get_size(self): raise exc
        def render(self, **k): raise exc
        def close(self): pass
    monkeypatch.setattr(s, "_pdf", [P()])
    return s


def test_page_size_wraps_a_non_valueerror_pdfium_failure(monkeypatch):    # mut 65 / L311
    s = _doc_with(monkeypatch, RuntimeError("pdfium boom"))
    with pytest.raises(raster.RasterError):
        s.page_size(0)


def test_render_wraps_a_non_valueerror_pdfium_failure(monkeypatch):       # mut 86 / L338
    s = _doc_with(monkeypatch, RuntimeError("pdfium boom"))
    with pytest.raises(raster.RasterError):
        s.render(0, 50)


def test_init_forms_failure_of_any_kind_is_ignored(monkeypatch):          # mut 69 / init_forms
    import pypdfium2
    def boom(self): raise RuntimeError("no forms")
    monkeypatch.setattr(pypdfium2.PdfDocument, "init_forms", boom)
    with raster.open_pdf(make_pdf(pages=1)) as d:
        assert d.page_count == 1


def test_finalizer_of_a_half_built_session_does_not_raise():              # mut 76 / L362
    s = object.__new__(raster._PdfiumSession)      # __init__ never ran: no _fg attribute
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        s.__del__()                                # must swallow the AttributeError (never raise from __del__)


def test_transparent_rgba_is_flattened_onto_white():                       # mut 20 (RGBA literal)
    buf = io.BytesIO(); Image.new("RGBA", (8, 8), (0, 0, 0, 0)).save(buf, format="TIFF")   # fully transparent black, not PNG-embeddable
    pdf = pikepdf.Pdf.new()
    xobj, w, h = C._image_xobject(pdf, buf.getvalue())
    raw = xobj.read_bytes()
    assert set(raw) == {255}, "transparent pixels must become white, not black"


def test_user_units_of_a_damaged_pdf_logs_no_repair_warnings(caplog):    # mut 92 (suppress_warnings)
    from synth import broken_xref
    damaged = broken_xref(make_pdf([{"userunit": 2.0}, {}]))
    raster._UU_CACHE.clear()
    with caplog.at_level(logging.DEBUG):
        assert raster._user_units(damaged) == (2.0, 1.0)
    assert [r for r in caplog.records if r.name.startswith("pikepdf")] == []


def test_worker_count_reads_the_real_cpu_count(monkeypatch):             # mut 100 (os.cpu_count() or 2 -> 2)
    monkeypatch.setattr(cpu.os, "cpu_count", lambda: 16)
    assert cpu.worker_count(env={}, remote=False) == cpu.CAP_LOCAL
    monkeypatch.setattr(cpu.os, "cpu_count", lambda: 3)
    assert cpu.worker_count(env={}, remote=False) == 2


def test_total_physical_ram_reports_the_os_value(monkeypatch):           # mut 107
    from types import SimpleNamespace
    monkeypatch.setattr(cpu, "_memstatus", lambda: SimpleNamespace(ullTotalPhys=8 * 2**30, ullAvailPhys=4 * 2**30))
    assert cpu.total_physical_ram() == 8 * 2**30


def test_remote_session_requires_the_rdp_dash_prefix(monkeypatch):      # mut 108
    monkeypatch.setattr(cpu, "IS_WINDOWS", False)
    monkeypatch.setenv("SESSIONNAME", "RDPX-1")
    assert cpu.is_remote_session() is False
    monkeypatch.setenv("SESSIONNAME", "rdp-tcp#3")
    assert cpu.is_remote_session() is True


def test_pdfinfo_of_a_damaged_pdf_logs_no_repair_warnings(caplog):       # mut: pdfinfo.py _open suppress_warnings
    from belegtool_compress import pdfinfo
    from synth import broken_xref
    damaged = broken_xref(make_pdf(pages=2))
    with caplog.at_level(logging.DEBUG):
        assert pdfinfo.page_count(damaged) == 2
    assert [r for r in caplog.records if r.name.startswith("pikepdf")] == []


def test_a_failing_pdfium_close_is_swallowed(monkeypatch):                # mut 58 / _close_locked
    s = raster.open_pdf(make_pdf(pages=1))
    class Boom:
        def close(self): raise RuntimeError("close failed")
    s._pdf = Boom()
    s.close()                                  # must not raise
    assert s.page_count == 0


def test_a_missing_pypdfium2_is_a_rastererror(monkeypatch):               # mut 60
    monkeypatch.setitem(sys.modules, "pypdfium2", None)    # `import pypdfium2` raises ImportError
    with pytest.raises(raster.RasterError):
        raster._pdfium()
