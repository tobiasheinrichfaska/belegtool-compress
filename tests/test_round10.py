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


def test_finalizing_a_leaked_session_outside_a_critical_section_releases_it_at_once(monkeypatch):
    lock = raster.PriorityLock()
    monkeypatch.setattr(raster, "PDFIUM_LOCK", lock)
    _leak_cyclic_foreground_session(make_pdf(pages=1))
    assert lock._fg_waiting == 1
    gc.collect()
    assert lock._fg_waiting == 0 and not lock._pending
