# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""R13 simplified pdfium lock: one plain ``_LOCK``, a counter ``_fg`` of running/waiting foreground CALLS, background
work polls until ``_fg == 0`` for at most ``_BG_WAIT_CAP``. ``close()`` / ``__del__`` never block (they park the pdfium
document when the lock is busy; the next call closes it under the lock). Regression tests for the self-deadlocks the
old PriorityLock/epoch/session design had (GC or close() on a thread that already holds the lock, an orphaned
foreground registration starving background work for good, FPDFBitmap_Destroy outside the lock)."""
import contextlib
import gc
import threading
import time

import pytest

from belegtool_compress import raster
from synth import make_pdf


def _within_deadline(fn, seconds=15) -> bool:
    t = threading.Thread(target=fn, daemon=True)
    t.start()
    t.join(seconds)
    return not t.is_alive()


@contextlib.contextmanager
def _held():
    """The calling thread holds the pdfium lock (as it does inside any rasterizer call)."""
    raster._LOCK.acquire()
    try:
        yield
    finally:
        raster._LOCK.release()


class _PdfSpy:
    """Stands in for the pypdfium2 document: records under which lock state it is closed."""

    def __init__(self, pdf):
        self._pdf = pdf
        self.closes = []

    def __getitem__(self, i):
        return self._pdf[i]

    def __len__(self):
        return len(self._pdf)

    def close(self):
        self.closes.append(raster._LOCK.locked())
        self._pdf.close()


def _spied_session(data):
    s = raster.open_pdf(data, background=False)
    spy = _PdfSpy(s._pdf)
    s._pdf = spy
    return s, spy


def _usable_afterwards(data):
    """The lock is free and a fresh call still works (also drains parked documents)."""
    assert _within_deadline(lambda: raster.open_pdf(data, background=True).close())
    with raster.open_pdf(data) as s:
        assert s.render(0, 20).size[0] > 0


# --------------------------------------------------------------------------- pins

def test_constants_are_pinned():
    assert raster.MAX_BITMAP_PIXELS == 256_000_000
    assert raster._BG_WAIT_CAP == 0.5


# --------------------------------------------------------------------------- GC / close on a lock-holding thread

@pytest.mark.usefixtures("no_auto_gc")
def test_gc_of_an_orphaned_generator_on_a_lock_holding_thread_does_not_deadlock():
    data = make_pdf(pages=1)

    def gen():
        with raster.open_pdf(data, background=False) as s:
            s.render(0, 20)
            yield

    g = gen()
    next(g)
    box = [g]
    box.append(box)  # cycle: only the GC (not refcounting) finalizes the generator -> GeneratorExit -> close()
    del g, box

    def collect_while_holding_the_lock():
        with _held():
            gc.collect()

    assert _within_deadline(collect_while_holding_the_lock), "close() inside gc.collect() deadlocked on the held lock"
    _usable_afterwards(data)


def test_close_on_a_lock_holding_thread_never_blocks_and_the_next_call_closes_under_the_lock():
    data = make_pdf(pages=1)
    s, spy = _spied_session(data)

    def close_while_holding_the_lock():
        with _held():
            s.close()
            assert s._pdf is None

    assert _within_deadline(close_while_holding_the_lock), "close() blocked on the lock its own thread holds"
    assert spy.closes == []  # parked, not yet closed (the lock was busy)
    _usable_afterwards(data)  # the next call drains the parked document under the lock
    assert spy.closes == [True]


@pytest.mark.usefixtures("no_auto_gc")
def test_del_on_a_lock_holding_thread_never_blocks_and_the_document_is_closed_under_the_lock_later():
    data = make_pdf(pages=1)
    s, spy = _spied_session(data)
    holder = [s]
    del s

    def drop_while_holding_the_lock():
        with _held():
            holder.clear()  # last reference -> __del__ runs on this lock-holding thread

    assert _within_deadline(drop_while_holding_the_lock), "__del__ blocked on the lock its own thread holds"
    assert spy.closes == []
    _usable_afterwards(data)
    assert spy.closes == [True]


def test_close_without_contention_closes_immediately_under_the_lock():
    s, spy = _spied_session(make_pdf(pages=1))
    s.close()
    assert spy.closes == [True]
    s.close()  # idempotent
    assert spy.closes == [True]


# --------------------------------------------------------------------------- an orphaned _fg counter

def test_an_orphaned_foreground_counter_starves_background_work_for_at_most_the_cap(monkeypatch):
    data = make_pdf(pages=1)
    monkeypatch.setattr(raster, "_fg", 1)  # a registration that is never removed
    done = []

    def background():
        t0 = time.monotonic()
        with raster.open_pdf(data, background=True) as s:
            s.render(0, 20)
        done.append(time.monotonic() - t0)

    assert _within_deadline(background, 20), "background work starved for good behind an orphaned counter"
    # open + render each wait the cap once; never more than one cap per call (+ generous scheduling slack)
    assert raster._BG_WAIT_CAP * 0.9 <= done[0] < 3 * raster._BG_WAIT_CAP + 5


# --------------------------------------------------------------------------- FPDFBitmap_Destroy under the lock

def test_the_bitmap_is_destroyed_under_the_lock(monkeypatch):
    from pypdfium2._helpers import bitmap as bitmap_mod
    destroys = []
    real = bitmap_mod.pdfium_c.FPDFBitmap_Destroy

    def spy(raw):
        destroys.append(raster._LOCK.locked())
        return real(raw)

    monkeypatch.setattr(bitmap_mod.pdfium_c, "FPDFBitmap_Destroy", spy)
    with raster.open_pdf(make_pdf(pages=1)) as s:
        s.render(0, 30)
        s.render(0, 30, gray=True)
    gc.collect()
    assert len(destroys) >= 2 and all(destroys), destroys


# --------------------------------------------------------------------------- scheduling

def test_a_foreground_call_overtakes_a_waiting_background_call():
    data = make_pdf(pages=1)
    bg_s = raster.open_pdf(data, background=True)
    fg_s = raster.open_pdf(data, background=False)
    order = []

    def run(name, s):
        s.render(0, 20)
        order.append(name)

    with _held():
        tb = threading.Thread(target=run, args=("bg", bg_s), daemon=True)
        tb.start()
        time.sleep(0.2)  # the background call is queued first
        tf = threading.Thread(target=run, args=("fg", fg_s), daemon=True)
        tf.start()
        time.sleep(0.2)
    tb.join(15)
    tf.join(15)
    bg_s.close()
    fg_s.close()
    assert order == ["fg", "bg"], order


def test_foreground_latency_under_background_load_stays_near_one_render():
    data = make_pdf(pages=1)
    stop = threading.Event()

    def load():
        with raster.open_pdf(data, background=True) as s:
            while not stop.is_set():
                s.render(0, 100)

    threads = [threading.Thread(target=load, daemon=True) for _ in range(3)]
    with raster.open_pdf(data, background=False) as fg:
        t0 = time.monotonic()
        for _ in range(5):
            fg.render(0, 100)
        alone = time.monotonic() - t0
        for t in threads:
            t.start()
        time.sleep(0.2)
        t0 = time.monotonic()
        for _ in range(5):
            fg.render(0, 100)
        loaded = time.monotonic() - t0
    stop.set()
    for t in threads:
        t.join(15)
    # a plain lock measured ~5x under 4 background threads; with foreground priority it is ~1-2x
    assert loaded < 3 * alone + 0.5, (alone, loaded)


def test_background_work_in_the_threads_own_foreground_session_does_not_block():
    data = make_pdf(pages=1)
    result = []

    def work():
        fg = raster.open_pdf(data, background=False)  # left open on purpose (the old contract made this hang)
        try:
            with raster.open_pdf(data, background=True) as bg:
                bg.render(0, 20)
            result.append("ok")
        finally:
            fg.close()

    assert _within_deadline(work), "background work behind the same thread's open foreground session hung"
    assert result == ["ok"]


def test_a_failed_foreground_open_leaves_no_registration():
    with pytest.raises(raster.RasterError):
        raster.open_pdf(b"%PDF-1.4 garbage", background=False)
    assert raster._fg == 0
    assert _within_deadline(lambda: raster.open_pdf(make_pdf(pages=1), background=True).close(), 5)
