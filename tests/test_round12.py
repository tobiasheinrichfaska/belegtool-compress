# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 12 (R12-2, R12-3): partial-state robustness of the priority lock / session finalizer."""
import gc
import threading

import pytest

from belegtool_compress import raster
from synth import make_pdf


def _within_deadline(fn, seconds=15) -> bool:
    t = threading.Thread(target=fn, daemon=True)
    t.start()
    t.join(seconds)
    return not t.is_alive()


def _background_can_acquire(lock, seconds=5) -> bool:
    return _within_deadline(lambda: (lock.acquire(True), lock.release()), seconds)


# --------------------------------------------------------------------------- R12-2: counter never below zero

def test_an_unmatched_unregister_cannot_drive_the_counter_negative():
    """Defence in depth: a negative ``_fg`` is truthy and would hold background work back (until the cap) for every
    later registration to come."""
    assert raster._fg == 0
    raster._unregister_fg()
    assert raster._fg == 0
    with raster._pdfium_call(False):
        assert raster._fg == 1
    assert raster._fg == 0


# --------------------------------------------------------------------------- R12-3: documented leak behaviour

def _spy_close_calls(monkeypatch):
    gc.collect()  # garbage of EARLIER tests (leaked cyclic sessions) must be finalized before the spy counts anything
    """Record whether the lock is busy at every pdfium ``FPDF_CloseDocument`` (the call both ``close()`` and pypdfium2's
    garbage-collection finalizer end in; it is looked up when the document is opened, so patch before opening)."""
    import pypdfium2._helpers.document as pdoc
    calls = []
    real = pdoc.pdfium_c.FPDF_CloseDocument

    def spy(handle):
        calls.append(raster._LOCK.locked())
        return real(handle)

    monkeypatch.setattr(pdoc.pdfium_c, "FPDF_CloseDocument", spy)
    return calls


@pytest.mark.usefixtures("no_auto_gc")
def test_an_explicitly_closed_session_closes_its_document_under_the_lock(monkeypatch):
    """The documented contract: ``close()`` / ``with`` run the pdfium close under ``_LOCK``."""
    calls = _spy_close_calls(monkeypatch)
    with raster.open_pdf(make_pdf(pages=1), background=False) as s:
        s.render(0, 40)
    assert calls == [True], "the document must be closed exactly once, while the lock is held"
    assert raster._fg == 0


@pytest.mark.usefixtures("no_auto_gc")
def test_a_dropped_session_closes_its_document_in_del_under_the_lock(monkeypatch):
    """A session that is merely dropped (refcount reaches zero) closes its document in ``__del__`` through the same
    non-blocking path as ``close()``: exactly once, under the lock when it is free, and it holds no registration."""
    calls = _spy_close_calls(monkeypatch)
    s = raster.open_pdf(make_pdf(pages=1), background=False)
    del s
    assert calls == [True], "the document must be closed exactly once, under the lock"
    assert raster._fg == 0


@pytest.mark.usefixtures("no_auto_gc")
def test_a_leaked_cyclic_session_is_still_cleaned_up_by_the_gc(monkeypatch):
    """The documented limit (module docstring): for CYCLIC garbage the collector runs pypdfium2's weakref finalizer
    BEFORE ``__del__``, so the document is closed on the collecting thread, not necessarily under the lock. It is
    closed exactly once, holds no registration, and background work is never held back."""
    calls = _spy_close_calls(monkeypatch)
    s = raster.open_pdf(make_pdf(pages=1), background=False)
    s.cycle = s
    del s
    gc.collect()
    assert len(calls) == 1, "the document must be closed (by the finalizer) exactly once"
    assert raster._fg == 0
    assert _within_deadline(lambda: raster.open_pdf(make_pdf(pages=1), background=True).close(), 5)
