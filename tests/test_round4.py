# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round-4 audit: R4-1 (sibling chunks stop), R4-2 (CandidateSet.copy keeps errors), R4-4 (1-based pages)
and the exact-boundary tests that kill the round-3 mutation survivors."""
import ctypes
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pikepdf
import pytest

from belegtool_compress import compress as C
from belegtool_compress import cpu, raster
from belegtool_compress.compress import CandidateSet
from test_compress_strict import _noisy_pdf
from test_round3 import _pages_pdf


# ---- R4-1 -------------------------------------------------------------------

def test_failing_chunk_stops_running_siblings(monkeypatch):
    """After a chunk fails with a non-cancel error, no sibling chunk may still be running when
    _render_pdf_as_images returns (they would hog the pool for the next method)."""
    pool = ThreadPoolExecutor(max_workers=4)
    monkeypatch.setattr(C, "_compress_pool", pool)
    monkeypatch.setattr(C, "_get_compress_pool", lambda: pool)
    monkeypatch.setattr(cpu, "worker_count", lambda *a, **k: 4)
    monkeypatch.setattr(cpu, "available_ram", lambda: 0)
    lock = threading.Lock()
    state = {"running": 0, "started": 0}
    all_started = threading.Event()

    def fake_chunk(input_bytes, indices, dpi, method, config, pil_mode, cancel=None, page_errors=None):
        with lock:
            state["running"] += 1
            state["started"] += 1
            if state["started"] == 4:
                all_started.set()
        try:
            all_started.wait(5)
            if indices[0] == 0:
                raise raster.RasterError("boom")
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if cancel is not None and cancel():
                    raise C.CompressionCancelled()
                time.sleep(0.002)
            return []
        finally:
            with lock:
                state["running"] -= 1

    monkeypatch.setattr(C, "_render_chunk", fake_chunk)
    try:
        with pytest.raises(raster.RasterError):
            C._render_pdf_as_images(_pages_pdf(60), dpi=50, method="jpg")
        assert state["started"] == 4
        assert state["running"] == 0
    finally:
        pool.shutdown(wait=True)


def test_failing_chunk_event_is_per_call_and_ors_the_callers_cancel(monkeypatch):
    pool = ThreadPoolExecutor(max_workers=4)
    monkeypatch.setattr(C, "_get_compress_pool", lambda: pool)
    monkeypatch.setattr(cpu, "worker_count", lambda *a, **k: 4)
    monkeypatch.setattr(cpu, "available_ram", lambda: 0)
    seen = []

    def fake_chunk(input_bytes, indices, dpi, method, config, pil_mode, cancel=None, page_errors=None):
        seen.append(cancel)
        return []

    monkeypatch.setattr(C, "_render_chunk", fake_chunk)
    try:
        C._render_pdf_as_images(_pages_pdf(60), dpi=50, method="jpg")  # no caller cancel
        assert all(callable(c) and c() is False for c in seen)
        seen.clear()
        C._render_pdf_as_images(_pages_pdf(60), dpi=50, method="jpg", cancel=lambda: True)
        assert all(c() is True for c in seen)
    finally:
        pool.shutdown(wait=True)


# ---- R4-2 -------------------------------------------------------------------

def test_candidateset_copy_keeps_independent_errors():
    r = CandidateSet({"a": b"x"})
    r.errors["png"] = "boom"
    c = r.copy()
    assert type(c) is CandidateSet and c == {"a": b"x"} and c.errors == {"png": "boom"}
    c.errors["jpg"] = "other"
    assert r.errors == {"png": "boom"}


def test_candidateset_from_candidateset_adopts_errors():
    r = CandidateSet({"a": b"x"})
    r.errors["png"] = "boom"
    c = CandidateSet(r)
    assert c.errors == {"png": "boom"} and c.errors is not r.errors
    assert CandidateSet(sorted(r.items())).errors == {}
    assert CandidateSet({"a": b"x"}).errors == {}


def test_plain_dict_conversions_drop_errors():
    r = CandidateSet({"a": b"x"})
    r.errors["png"] = "boom"
    for plain in (dict(r), {**r}, r | {}):
        assert not hasattr(plain, "errors")


# ---- R4-4 -------------------------------------------------------------------

def test_raster_page_numbers_are_one_based(monkeypatch):
    monkeypatch.setattr(raster, "MAX_BITMAP_PIXELS", 1)
    with raster.open_pdf(_pages_pdf(2)) as doc:
        with pytest.raises(raster.RasterError, match=r"Seite 2 bei"):
            doc.render(1, 72)
    monkeypatch.setattr(raster, "MAX_BITMAP_PIXELS", 256_000_000)

    def boom(self, **kw):
        raise ValueError("kaputt")

    with raster.open_pdf(_pages_pdf(2)) as doc:
        import pypdfium2
        monkeypatch.setattr(pypdfium2.PdfPage, "render", boom)
        with pytest.raises(raster.RasterError, match=r"Seite 2 nicht renderbar"):
            doc.render(1, 72)


def test_failed_second_page_is_reported_as_page_2():
    res = C.compress_all_methods(_noisy_pdf(userunit_page2=1e7), dpi=100)
    assert any("Seite 2 " in r for r in res.errors.values())
    assert not any("Seite 1 " in r for r in res.errors.values())


def test_log_page_number_is_one_based(monkeypatch, caplog):
    def bad(*a, **k):
        raise ValueError("kaputt")

    monkeypatch.setattr(C, "_render_one_page", bad)
    caplog.set_level("WARNING", logger="belegtool_compress")
    C._render_chunk(_pages_pdf(2), [1], 50, "jpg", C.DEFAULT_CONFIG, "L", None, [])
    assert any("Fehler bei Seite 2:" in r.message for r in caplog.records)


# ---- test gaps: min(page_errors) ----------------------------------------------

def test_lowest_failing_page_is_reported(monkeypatch):
    real = raster._PdfiumSession.render

    def render(self, index, dpi, gray=False):
        if index in (1, 2):
            raise raster.RasterError(f"Seite {index + 1} kaputt")
        return real(self, index, dpi, gray)

    monkeypatch.setattr(raster._PdfiumSession, "render", render)
    res = C.compress_all_methods(_pages_pdf(3), dpi=50, config=C.CompressionConfig(methods=("jpg",)))
    reason = res.errors["jpg"]
    assert "Seite 2 kaputt" in reason and "Seite 3" not in reason


def test_lowest_failing_page_on_the_pool_path(monkeypatch):
    pool = ThreadPoolExecutor(max_workers=4)
    monkeypatch.setattr(C, "_get_compress_pool", lambda: pool)
    monkeypatch.setattr(cpu, "worker_count", lambda *a, **k: 4)
    monkeypatch.setattr(cpu, "available_ram", lambda: 0)
    real = raster._PdfiumSession.render

    def render(self, index, dpi, gray=False):
        if index in (10, 40):
            raise raster.RasterError(f"Seite {index + 1} kaputt")
        return real(self, index, dpi, gray)

    monkeypatch.setattr(raster._PdfiumSession, "render", render)
    try:
        res = C.compress_all_methods(_pages_pdf(60), dpi=50, config=C.CompressionConfig(methods=("jpg",)))
    finally:
        pool.shutdown(wait=True)
    reason = res.errors["jpg"]
    assert "Seite 11 kaputt" in reason and "Seite 41" not in reason


# ---- test gaps: cpu.py ---------------------------------------------------------

def test_worker_override_one_is_honoured():
    assert cpu.worker_count(env={"BELEG_WORKERS": "1"}, cpu_count=8, remote=False) == 1
    assert cpu.worker_count(env={}, cpu_count=8, remote=False) == 4


def _fake_windll(returns, avail=123):
    seen = {}

    def gmse(ref):
        obj = ref._obj
        seen["dwLength"] = obj.dwLength
        seen["size"] = ctypes.sizeof(obj)
        obj.ullAvailPhys = avail
        return returns

    return SimpleNamespace(kernel32=SimpleNamespace(GlobalMemoryStatusEx=gmse)), seen


def test_memstatus_sets_dwlength_and_returns_the_struct(monkeypatch):
    fake, seen = _fake_windll(1)
    monkeypatch.setattr(ctypes, "windll", fake, raising=False)
    stat = cpu._memstatus()
    assert seen["dwLength"] == seen["size"] >= 64  # 64 on Windows (DWORD = 4 B), 72 where c_ulong is 8 B
    assert stat.ullAvailPhys == 123


def test_memstatus_failure_is_none(monkeypatch):
    fake, _ = _fake_windll(0)
    monkeypatch.setattr(ctypes, "windll", fake, raising=False)
    assert cpu._memstatus() is None


def test_available_ram_branches(monkeypatch):
    monkeypatch.setattr(cpu, "IS_WINDOWS", True)
    monkeypatch.setattr(cpu, "_memstatus", lambda: SimpleNamespace(ullAvailPhys=7))
    assert cpu.available_ram() == 7
    monkeypatch.setattr(cpu, "_memstatus", lambda: None)
    assert cpu.available_ram() == 0
    monkeypatch.setattr(cpu, "IS_WINDOWS", False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(cpu, "_meminfo_available", lambda: 42)
    assert cpu.available_ram() == 42
    monkeypatch.setattr(sys, "platform", "darwin")
    assert cpu.available_ram() == 0


# ---- test gaps: _ram_limited_workers -------------------------------------------

class _Src:
    def __init__(self, sizes):
        self.sizes = sizes

    def page_size(self, i):
        s = self.sizes[i]
        if isinstance(s, Exception):
            raise s
        return s


A4 = (595, 842)
_BPW = int(595 * 842 * 7) + (1 << 20)  # 4555506 at 72 dpi


def _limited(monkeypatch, sizes, avail, workers=8):
    monkeypatch.setattr(cpu, "available_ram", lambda: avail)
    return C._ram_limited_workers(_Src(sizes), workers, len(sizes), 72, C.DEFAULT_CONFIG)


def test_ram_cap_exact_boundary(monkeypatch):
    assert _BPW == 4555506
    assert _limited(monkeypatch, [A4], 2 * _BPW * 3) == 3
    assert _limited(monkeypatch, [A4], 2 * _BPW * 3 - 2) == 2
    assert _limited(monkeypatch, [A4], 2 * _BPW * 5) == 5


def test_ram_cap_uses_the_largest_page_and_skips_unreadable(monkeypatch):
    small = (100, 100)
    a = _limited(monkeypatch, [small, A4, small], 2 * _BPW * 3)
    b = _limited(monkeypatch, [A4, small], 2 * _BPW * 3)
    c = _limited(monkeypatch, [small, RuntimeError("x"), A4], 2 * _BPW * 3)
    assert a == b == c == 3


def test_ram_cap_unknown_ram_is_unchanged(monkeypatch):
    assert _limited(monkeypatch, [A4], 0) == 8


def test_page_pixels_default_keeps_the_physical_size():
    # default config: a 1190x842 (A3 landscape) sheet is below the long-edge cap -> rendered at the full dpi
    assert C.DEFAULT_CONFIG.max_width_pt is None
    assert C._page_pixels(1190, 842, 144, C.DEFAULT_CONFIG) == (1190 * 2) * (842 * 2)
    # the legacy width clamp still works when asked for: dpi 144 * 595/1190 = 72
    legacy = C.CompressionConfig(max_width_pt=595.0)
    assert C._page_pixels(1190, 842, 144, legacy) == 1190 * 842
    # an oversized sheet (long edge 2480 = 2 x cap 1240) is rendered at half the dpi
    assert C._page_pixels(2480, 1000, 144, C.DEFAULT_CONFIG) == 2480 * 1000
