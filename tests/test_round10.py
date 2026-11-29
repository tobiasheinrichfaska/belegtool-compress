# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 10 (R10-2 .. R10-4): page-count guard consistency, a deadlock-free session finalizer and the real
survivors of the round-10 mutation run (124 fresh mutants: 102 killed, 22 survived = 13 equivalent, 2 Windows-only,
7 real; the 7 are pinned below). No PyMuPDF needed."""
import io

import pikepdf
import pytest

from belegtool_compress import compress as C
from synth import make_pdf


def _tiny_pdf(pages: int) -> bytes:
    pdf = pikepdf.Pdf.new()
    for _ in range(pages):
        pdf.add_blank_page(page_size=(50, 50))
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def _compressible_one_page() -> bytes:
    return make_pdf(pages=1, rects=[(i % 500, i % 700, 10, 10, (.1, .2, .3)) for i in range(600)])


@pytest.mark.parametrize("out_pages", [2, 0])
def test_compress_pdf_bytes_rejects_a_page_count_change_in_either_direction(monkeypatch, out_pages):
    """R10-2: ``compress_pdf_bytes`` guarded ``n_out < n_in`` while ``compress_all_methods`` guards ``!=``: a result with
    MORE pages (pdfium seeing more pages than pikepdf) was returned. Kills ``!=`` -> ``<``."""
    src = _compressible_one_page()
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda *a, **k: _tiny_pdf(max(out_pages, 1)) if out_pages else _tiny_pdf(1))
    if out_pages == 0:  # fewer pages: re-encode of a 1-page render, so fake the count instead
        monkeypatch.setattr(C, "_strict_page_count", lambda data: 1 if data == src else 0)
    assert C.compress_pdf_bytes(src, 100, "jpg") == src


def test_compress_pdf_bytes_accepts_an_equal_page_count(monkeypatch):
    """The guard must not reject the normal case (1 page in, 1 page out, smaller)."""
    src = _compressible_one_page()
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda *a, **k: _tiny_pdf(1))
    out = C.compress_pdf_bytes(src, 100, "jpg")
    assert out != src and len(out) < len(src)


# --------------------------------------------------------------------------- R10-3: finalizer vs. the lock's critical section

import gc
import threading

from belegtool_compress import raster


def _leak_cyclic_foreground_session(data: bytes) -> None:
    s = raster.open_pdf(data, background=False)  # never closed; cyclic so only the GC (not refcounting) finalizes it
    s.cycle = s


def _within_deadline(fn, seconds=15) -> bool:
    t = threading.Thread(target=fn, daemon=True)
    t.start()
    t.join(seconds)
    return not t.is_alive()


def _gc_inside_critical_section(lock, when):
    """Make the GC run inside the lock's own critical section (before / after its pending-drain), the way it can at
    any bytecode boundary on a thread that holds the condition lock."""
    real = lock._drain_locked
    fired = []

    def drain():
        if fired:
            return real()
        fired.append(1)
        if when == "before":
            gc.collect()
        real()
        if when == "after":
            gc.collect()

    lock._drain_locked = drain


@pytest.mark.usefixtures("no_auto_gc")
@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("op", ["acquire", "release", "enter", "leave"])
def test_gc_finalizing_a_leaked_session_inside_the_lock_does_not_deadlock(monkeypatch, when, op):
    """R10-3: ``_PdfiumSession.__del__`` took the (non-reentrant) condition lock; a GC run inside the lock's critical
    section on the same thread deadlocked on itself. The finalizer is now lock-free when the lock is busy and the
    holder applies the queued leave before/after it leaves its critical section."""
    lock = raster.PriorityLock()  # isolated: a regression must not poison the shared lock for later tests
    monkeypatch.setattr(raster, "PDFIUM_LOCK", lock)
    _leak_cyclic_foreground_session(make_pdf(pages=1))
    assert lock._fg_waiting == 1
    lock._fg_waiting += 1  # the operation under test needs its own registration for "leave"
    _gc_inside_critical_section(lock, when)

    def operation():
        if op == "acquire":
            lock.acquire(False)
            lock.release()
        elif op == "release":
            lock.release()
        elif op == "enter":
            lock.foreground_enter()
            lock._fg_waiting -= 1
        else:
            lock.foreground_leave()

    assert _within_deadline(operation), f"GC inside {op} ({when} the drain) deadlocked"
    expected = 0 if op == "leave" else 1  # own registration (+1) minus the operation's own change, minus the finalized session
    assert lock._fg_waiting == expected, "the queued leave of the finalized session was lost or applied twice"
    assert not lock._pending


@pytest.mark.usefixtures("no_auto_gc")
def test_finalized_foreground_session_wakes_a_waiting_background_acquirer(monkeypatch):
    lock = raster.PriorityLock()
    monkeypatch.setattr(raster, "PDFIUM_LOCK", lock)
    _leak_cyclic_foreground_session(make_pdf(pages=1))
    woke = threading.Event()

    def background_waiter():
        lock.acquire(True)
        woke.set()
        lock.release()

    t = threading.Thread(target=background_waiter, daemon=True)
    t.start()
    assert not woke.wait(0.3), "the background acquirer must wait behind the (leaked) foreground session"
    gc.collect()
    assert woke.wait(15), "background acquirer starved behind a finalized foreground session"
    t.join(5)
    assert lock._fg_waiting == 0


@pytest.mark.usefixtures("no_auto_gc")
def test_finalizing_a_leaked_session_outside_a_critical_section_releases_it_at_once(monkeypatch):
    lock = raster.PriorityLock()
    monkeypatch.setattr(raster, "PDFIUM_LOCK", lock)
    _leak_cyclic_foreground_session(make_pdf(pages=1))
    assert lock._fg_waiting == 1
    gc.collect()
    assert lock._fg_waiting == 0 and not lock._pending


# --------------------------------------------------------------------------- R10-4: the real round-10 survivors
"""Equivalent / no-op mutants of the round-10 run, deliberately WITHOUT a test (13):
  * ``png_compress_level`` 6 -> 5 in the compressor default: any deflate level decodes to identical pixels and
    the contract names no level for the default;
  * ``break`` after IEND in ``_png_idat``: the input is Pillow's own PNG, which ends at IEND; the loop ends by length;
  * ``return None`` -> ``None`` (5 generator no-ops: the value is already None), ``0.0 * 2`` (no-op arithmetic);
  * white base 255 -> 256 for the alpha flatten: Pillow clamps, the pixel set is {255} either way;
  * ``page_w > max_width_pt`` -> ``>=``: at equality ``scale = min(scale, 1.0)`` is the same scale;
  * an ``IndexError`` message text; ``os.cpu_count() or 2`` -> ``or 1`` (both give ``worker_count`` 1);
  * ``longest > 0`` -> ``>= 0`` (0 > 65000 is false anyway)."""
import ctypes
from types import SimpleNamespace

from belegtool_compress import cpu, pdfinfo


@pytest.mark.parametrize("field", ["max_long_edge_pt", "max_width_pt"])
def test_config_rejects_an_int_beyond_float_range(field):
    """Kills (#18): ``except OverflowError: ok = False`` -> ``pass`` (a stale ``ok`` accepted ``10**400``)."""
    with pytest.raises(ValueError):
        C.CompressionConfig(**{field: 10 ** 400})


@pytest.mark.parametrize("field", ["max_long_edge_pt", "max_width_pt"])
@pytest.mark.parametrize("value", [0.5, 1, 1e-9])
def test_config_accepts_small_positive_edge_limits(field, value):
    """Kills (#43): ``value > 0`` -> ``value > 1`` (README: any finite number > 0 is valid)."""
    assert getattr(C.CompressionConfig(**{field: value}), field) == value
    with pytest.raises(ValueError):
        C.CompressionConfig(**{field: 0})


def test_reencode_pdf_structure_actually_rewrites_a_valid_pdf():
    """Kills (#39): removing ``reader = PdfReader(...)`` degrades the function to the identity (the NameError is
    swallowed by its ``except``). A real rewrite changes the bytes and keeps every page."""
    data = make_pdf(pages=2, rects=[(i % 500, i % 700, 10, 10, (.1, .2, .3)) for i in range(50)])
    out = C.reencode_pdf_structure(data)
    assert out != data and out.startswith(b"%PDF")
    with pikepdf.open(io.BytesIO(out)) as a, pikepdf.open(io.BytesIO(data)) as b:
        assert len(a.pages) == len(b.pages) == 2


def test_the_pdfium_document_is_closed_exactly_once(monkeypatch):
    """Kills (#76): negating ``if pdf is not None`` in ``_close_locked`` leaks the document."""
    import pypdfium2 as pdfium
    closed = []
    real = pdfium.PdfDocument.close

    def spy(self):
        closed.append(1)
        return real(self)

    monkeypatch.setattr(pdfium.PdfDocument, "close", spy)
    with raster.open_pdf(make_pdf(pages=1)) as s:
        s.render(0, 50)
        assert closed == []
    assert closed == [1]


def test_a_failed_open_releases_its_foreground_registration_immediately(monkeypatch):
    """Kills (#65): without ``except BaseException: self._leave_foreground()`` a failed open keeps its foreground
    registration for as long as the exception (and its traceback frame) is alive, and every background render
    blocks until then."""
    lock = raster.PriorityLock()
    monkeypatch.setattr(raster, "PDFIUM_LOCK", lock)
    kept = None
    try:
        raster.open_pdf(b"%PDF-garbage", background=False)
    except raster.RasterError as e:
        kept = e
    assert kept is not None
    assert lock._fg_waiting == 0
    done = threading.Event()

    def background():
        lock.acquire(True)
        lock.release()
        done.set()

    threading.Thread(target=background, daemon=True).start()
    assert done.wait(15), "a background acquirer is blocked by a failed open's registration"


def _pdf_with_boxes(media, crop):
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=media)
    pdf.pages[0].obj.CropBox = pikepdf.Array(crop)
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()


def test_zero_width_cropbox_falls_back_to_the_mediabox():
    """Kills (#112): ``b[0] < b[2]`` -> ``b[1] < b[2]`` in ``_usable`` (a zero-WIDTH box would count as usable)."""
    assert pdfinfo.page_dims(_pdf_with_boxes((612, 792), [100, 0, 100, 500])) == [(612, 792)]


def test_zero_height_cropbox_falls_back_to_the_mediabox():
    assert pdfinfo.page_dims(_pdf_with_boxes((612, 792), [0, 100, 500, 100])) == [(612, 792)]


def test_cropbox_overhanging_the_mediabox_horizontally_is_clamped_to_its_width():
    """Kills (#110): ``min(media[2], crop[2])`` -> ``min(media[3], crop[2])`` (needs a non-square page: 612 wide, 792 high)."""
    assert pdfinfo.page_dims(_pdf_with_boxes((612, 792), [0, 0, 700, 500])) == [(612, 500)]
    assert pdfinfo.page_dims(_pdf_with_boxes((612, 792), [0, 0, 500, 900])) == [(500, 792)]


# -- the Windows GetSystemTimes reader, driven with a fake ``ctypes.windll`` on every OS (#86 / #95)

def _fake_windll(monkeypatch, result, values=(10, 100, 50)):
    """``GetSystemTimes(idle, kernel, user)`` writes FILETIMEs (idle, kernel, user) and returns ``result``."""
    def get_system_times(idle, kernel, user):
        for ref, value in zip((idle, kernel, user), values):
            ft = ref._obj
            ft.dwHighDateTime, ft.dwLowDateTime = value >> 32, value & 0xFFFFFFFF
        return result

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=SimpleNamespace(GetSystemTimes=get_system_times)),
                        raising=False)


def test_read_system_times_returns_the_three_filetimes_on_windows(monkeypatch):
    """Kills (#86) ``not IS_WINDOWS`` -> ``IS_WINDOWS`` (would return None here) and (#95) ``not ok`` -> ``ok``
    (would return None for a successful call). Also pins the (idle, kernel, user) order and the 64-bit assembly."""
    monkeypatch.setattr(cpu, "IS_WINDOWS", True)
    _fake_windll(monkeypatch, 1, values=(10, (3 << 32) | 5, 50))
    assert cpu.SystemCpuSampler._read_system_times() == (10, (3 << 32) | 5, 50)


def test_read_system_times_is_none_when_the_call_fails_or_off_windows(monkeypatch):
    monkeypatch.setattr(cpu, "IS_WINDOWS", True)
    _fake_windll(monkeypatch, 0)
    assert cpu.SystemCpuSampler._read_system_times() is None   # GetSystemTimes returned FALSE
    monkeypatch.setattr(cpu, "IS_WINDOWS", False)
    _fake_windll(monkeypatch, 1)
    assert cpu.SystemCpuSampler._read_system_times() is None   # not Windows: no reader


def test_default_sampler_reads_through_the_real_reader_on_windows(monkeypatch):
    """End to end through ``SystemCpuSampler()`` with the default reader: 50% busy between two samples."""
    monkeypatch.setattr(cpu, "IS_WINDOWS", True)
    sampler = cpu.SystemCpuSampler()
    _fake_windll(monkeypatch, 1, values=(0, 100, 0))
    assert sampler.load() == 0.0                      # first call: no baseline
    _fake_windll(monkeypatch, 1, values=(50, 200, 0))  # +50 idle of +100 total
    assert sampler.load() == pytest.approx(0.5)
