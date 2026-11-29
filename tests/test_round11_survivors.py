# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 11 (R11-2): the survivors of the round-11 mutation run (128 fresh mutants: 102 killed + 7 killed by timeout +
19 survived = 7 real gaps (#2 #33 #66 #104 #110 #124 #126), the Windows-only constant #111, #32 (``suppress_warnings``:
not equivalent, pinned via the ``pikepdf`` log) and 10 equivalent ones). All pinned below except the equivalents.
Each test was verified to kill its mutant by re-applying it in a copy. No PyMuPDF needed.

Equivalent / diagnostic mutants of the round-11 run, deliberately WITHOUT a test (10):
  * ``0.0 * 2`` (no-op arithmetic); an ``IndexError`` message text; the ``w*scale`` error message text;
  * ``available_ram() <= 0`` -> ``< 0``: ``workers_for_ram`` returns the unchanged workers for an available RAM of 0;
  * ``self._raw = raw`` (dead store, never read); ``_pending = deque()`` in ``_reset_after_fork``: stale entries carry
    the old epoch and are ignored by the drain anyway;
  * ``d_total <= 0`` -> ``<= 1`` (one FILETIME tick = 100 ns);
  * the warn-once key slice ``[:32]`` (cache key only); ``abs(v) <= _MAX_BOX`` at the exact boundary value;
  * ``longest > 0`` -> ``> 1``: a page of <= 1 pt needs dpi > 4.6e6 to exceed the side cap, the pixel budget check caps it
    anyway."""
import logging
import os
from types import SimpleNamespace

import pytest

from belegtool_compress import compress as C
from belegtool_compress import cpu, pixels, raster
from synth import broken_xref, make_pdf


def test_documented_defaults_are_pinned():
    """Kills ``compress_pdf_bytes(dpi=150)`` -> 151 and ``jpeg_quality`` 60 -> 61."""
    assert C.compress_pdf_bytes.__defaults__[0] == 150
    assert C.DEFAULT_CONFIG.jpeg_quality == 60


def test_a_document_whose_length_fails_after_opening_is_closed(monkeypatch):
    """Kills removing ``self._close_locked()`` from the failed-open path (the pdfium document leaked)."""
    import pypdfium2 as pdfium
    lock = raster.PriorityLock()
    monkeypatch.setattr(raster, "PDFIUM_LOCK", lock)
    closed = []
    real_close = pdfium.PdfDocument.close

    def spy(self):
        closed.append(1)
        return real_close(self)

    def boom(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(pdfium.PdfDocument, "close", spy)
    monkeypatch.setattr(pdfium.PdfDocument, "__len__", boom)
    with pytest.raises(raster.RasterError):
        raster.open_pdf(make_pdf(pages=1), background=False)
    assert closed == [1]
    assert lock._fg_waiting == 0 and not lock._busy


def test_worker_count_without_a_known_cpu_count_assumes_two_cores(monkeypatch):
    """Kills ``os.cpu_count() or 2`` -> ``or 3`` (2 cores -> 1 worker; 3 cores -> 2)."""
    monkeypatch.setattr(os, "cpu_count", lambda: None)
    assert cpu.worker_count(env={}, remote=False) == 1


def test_total_physical_ram_is_zero_when_the_query_fails(monkeypatch):
    """Kills ``0`` -> ``None`` as the failure value (works on every OS: the query is stubbed)."""
    monkeypatch.setattr(cpu, "_memstatus", lambda: None)
    assert cpu.total_physical_ram() == 0
    assert isinstance(cpu.total_physical_ram(), int)


def test_dpi_floor_is_one_for_absurd_pages():
    """Kills ``max(1, ..)`` -> ``max(2, ..)`` in both clamps (side cap and pixel budget)."""
    assert pixels.capped_dpi_for_size(1.2e6, 1.2e6, 150) == 1
    assert pixels.capped_dpi_for_size(1e8, 1, 150) == 1  # side cap alone: int(65000 * 72 / 1e8) == 0


def test_remote_session_asks_windows_for_sm_remotesession(monkeypatch):
    """Kills a wrong ``_SM_REMOTESESSION`` constant: only the metric 0x1000 reports a remote session."""
    import ctypes
    asked = []

    def get_system_metrics(index):
        asked.append(index)
        return 1 if index == 0x1000 else 0

    monkeypatch.setattr(cpu, "IS_WINDOWS", True)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(GetSystemMetrics=get_system_metrics)),
                        raising=False)
    monkeypatch.delenv("SESSIONNAME", raising=False)
    assert cpu.is_remote_session() is True
    assert asked == [0x1000]
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(GetSystemMetrics=lambda i: 0)),
                        raising=False)
    assert cpu.is_remote_session() is False


def test_strict_page_count_of_a_damaged_pdf_reports_no_repair_warnings(caplog):
    """Mutant #32 (``suppress_warnings=True`` -> False) is NOT equivalent: pikepdf/qpdf then log the xref repair on the
    ``pikepdf`` logger (and stderr) for every guard call, i.e. twice per compression. Same page count either way."""
    damaged = broken_xref(make_pdf(pages=2))
    with caplog.at_level(logging.DEBUG):
        assert C._strict_page_count(damaged) == 2
    assert [r for r in caplog.records if r.name.startswith("pikepdf")] == []
