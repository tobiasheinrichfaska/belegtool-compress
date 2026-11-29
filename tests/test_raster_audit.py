# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Regression: an abandoned foreground session closes its document under PDFIUM_LOCK when garbage-collected."""

import gc

from belegtool_compress import raster
from synth import make_pdf


class _Recorder:
    def __init__(self, inner, log):
        self._inner = inner
        self._log = log

    def close(self):
        self._log.append(raster.PDFIUM_LOCK._busy)  # lock must be held during close
        self._inner.close()

    def __len__(self):
        return len(self._inner)


def test_del_while_lock_busy_defers_close_until_lock_free():
    import threading

    log = []
    sess = raster._PdfiumSession(make_pdf(), background=False)
    sess._pdf = _Recorder(sess._pdf, log)
    recorder = sess._pdf

    held = threading.Event()
    release = threading.Event()

    def holder():  # another thread holds PDFIUM_LOCK while the session is collected
        raster.PDFIUM_LOCK.acquire()
        held.set()
        release.wait(10)
        raster.PDFIUM_LOCK.release()

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert held.wait(10)
        del sess
        gc.collect()
        assert log == []  # busy branch: not closed unlocked
        assert any(d is recorder for d in raster._DEFERRED_DOCS)  # parked instead
    finally:
        release.set()
        t.join(10)

    assert log == []  # still open: nothing closed until a locked drain runs
    # the next session close acquires the lock and drains the parked document
    other = raster._PdfiumSession(make_pdf(), background=False)
    other.close()
    assert log == [True]  # closed while the lock was held
    assert raster._DEFERRED_DOCS == []
    assert raster.PDFIUM_LOCK._busy is False
    assert raster.PDFIUM_LOCK._fg_waiting == 0

    log = []
    sess = raster._PdfiumSession(make_pdf(), background=False)
    sess._pdf = _Recorder(sess._pdf, log)
    del sess
    gc.collect()
    assert log == [True]  # close() ran while the lock was held
    assert raster.PDFIUM_LOCK._busy is False
    assert raster.PDFIUM_LOCK._fg_waiting == 0


# --------------------------------------------------------------------------- render path closes the bitmap

class _BitmapRec:
    def __init__(self, inner, log, fail_convert):
        self._inner = inner
        self._log = log
        self._fail = fail_convert

    def to_pil(self):
        if self._fail:
            raise RuntimeError("conversion failed")
        return self._inner.to_pil()

    def close(self):
        self._log.append(("bitmap.close", raster.PDFIUM_LOCK._busy))
        self._inner.close()


class _PageRec:
    def __init__(self, inner, log, fail_convert):
        self._inner = inner
        self._log = log
        self._fail = fail_convert

    def get_size(self):
        return self._inner.get_size()

    def render(self, **kw):
        return _BitmapRec(self._inner.render(**kw), self._log, self._fail)

    def close(self):
        self._inner.close()


class _DocRec:
    def __init__(self, inner, log, fail_convert=False):
        self._inner = inner
        self._log = log
        self._fail = fail_convert

    def __getitem__(self, index):
        return _PageRec(self._inner[index], self._log, self._fail)

    def __len__(self):
        return len(self._inner)

    def close(self):
        self._inner.close()


def test_render_closes_bitmap_under_lock_after_conversion():
    log = []
    sess = raster._PdfiumSession(make_pdf(), background=False)
    sess._pdf = _DocRec(sess._pdf, log)
    try:
        img = sess.render(0, 36)
        assert img.mode == "RGB" and img.size[0] > 0
        assert log == [("bitmap.close", True)]  # closed while PDFIUM_LOCK was held
    finally:
        sess.close()
    assert raster.PDFIUM_LOCK._busy is False


def test_render_closes_bitmap_when_conversion_fails():
    import pytest

    log = []
    sess = raster._PdfiumSession(make_pdf(), background=False)
    sess._pdf = _DocRec(sess._pdf, log, fail_convert=True)
    try:
        with pytest.raises(raster.RasterError):
            sess.render(0, 36)
        assert log == [("bitmap.close", True)]  # the finally still closes it, under the lock
    finally:
        sess.close()
    assert raster.PDFIUM_LOCK._busy is False
    assert raster.PDFIUM_LOCK._fg_waiting == 0


# --------------------------------------------------------------------------- nested sessions

def test_background_open_inside_own_foreground_session_does_not_deadlock():
    import threading

    raw = make_pdf()
    result = {}

    def work():  # one thread: an open foreground session, then a background session opened inside it
        with raster.open_pdf(raw, background=False) as fg:
            with raster.open_pdf(raw, background=True) as bg:
                result["bg"] = bg.render(0, 36).size
            result["fg"] = fg.page_size(0)

    t = threading.Thread(target=work, daemon=True)
    t.start()
    try:
        t.join(5)
        assert not t.is_alive(), "nested background session blocked on its own foreground session"
        assert result["bg"][0] > 0 and result["fg"][0] > 0
        assert raster.PDFIUM_LOCK._busy is False
        assert raster.PDFIUM_LOCK._fg_waiting == 0
    finally:
        # on regression the stuck thread holds the leaked _fg_waiting: reset it and wake waiters so later tests run
        with raster.PDFIUM_LOCK._cv:
            raster.PDFIUM_LOCK._fg_waiting = 0
            raster.PDFIUM_LOCK._cv.notify_all()
        t.join(5)


class _SignallingCV:
    """Condition wrapper that reports each ``wait()`` call, so a test can tell when a thread is blocked."""

    def __init__(self, inner, on_wait):
        self._inner = inner
        self._on_wait = on_wait

    def __enter__(self):
        return self._inner.__enter__()

    def __exit__(self, *exc):
        return self._inner.__exit__(*exc)

    def wait(self, timeout=None):
        self._on_wait()
        return self._inner.wait(timeout)

    def notify_all(self):
        return self._inner.notify_all()


def test_background_wait_honours_own_count_decremented_during_wait():
    import threading

    lock = raster.PriorityLock()
    waits = []
    first_wait = threading.Event()
    second_wait = threading.Event()

    def on_wait():
        waits.append(1)
        (first_wait if len(waits) == 1 else second_wait).set()

    lock._cv = _SignallingCV(lock._cv, on_wait)
    main_cell = lock.foreground_enter()  # main thread's foreground session: _fg_waiting = 1
    registered = threading.Event()
    done = threading.Event()
    worker_cell = {}

    def worker():
        worker_cell["c"] = lock.foreground_enter()  # worker's own foreground session: _fg_waiting = 2
        registered.set()
        lock.acquire(background=True)  # own count 1, other session 1 -> must wait
        done.set()
        lock.release()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        assert registered.wait(5)
        assert first_wait.wait(5)
        assert not done.is_set()
        # the worker's own session ends during the wait (e.g. closed by GC elsewhere): own count drops to 0
        lock.foreground_leave(worker_cell["c"])
        # the other thread's session still blocks it: the fresh own count must be re-read and it must wait again
        assert second_wait.wait(5), "background acquirer did not re-check after its own count decreased"
        assert not done.is_set()
    finally:
        lock.foreground_leave(main_cell)  # nothing foreground left: the worker may proceed
        t.join(5)
    assert done.is_set()
    assert not t.is_alive()
    assert lock._busy is False
    assert lock._fg_waiting == 0


def test_user_units_parsed_once_per_compress_call_with_parallel_workers(monkeypatch):
    import pikepdf

    from belegtool_compress import compress as cpb

    raw = make_pdf(pages=6) + b"\n% UserUnit\n"  # marker makes the parse path run
    calls = []
    real_open = pikepdf.open

    def counting_open(*args, **kwargs):
        calls.append(1)
        return real_open(*args, **kwargs)

    monkeypatch.setattr(pikepdf, "open", counting_open)
    monkeypatch.setattr(cpb, "_PARALLEL_MIN_PAGES", 2)
    monkeypatch.setattr(cpb.cpu, "worker_count", lambda: 3)
    monkeypatch.setattr(cpb, "_strict_page_count", lambda data: 6)
    cpb.compress_pdf_bytes(raw, dpi=36)
    assert len(calls) == 1  # one parse; workers reuse the precomputed tuple


def test_open_pdf_uses_given_user_units_without_parsing(monkeypatch):
    import pikepdf

    raw = make_pdf() + b"\n% UserUnit\n"
    monkeypatch.setattr(pikepdf, "open", lambda *a, **k: (_ for _ in ()).throw(AssertionError("parsed")))
    with raster.open_pdf(raw, user_units=(2.0,)) as s:
        w, _h = s.page_size(0)
    with raster.open_pdf(raw, user_units=()) as s:
        w1, _ = s.page_size(0)
    assert abs(w - 2 * w1) < 1e-6


def test_background_open_still_yields_to_foreground_of_other_thread():
    import threading

    raw = make_pdf()
    fg = raster._PdfiumSession(raw, background=False)  # held by the main thread
    done = threading.Event()

    def bg():
        raster._PdfiumSession(raw, background=True).close()
        done.set()

    t = threading.Thread(target=bg, daemon=True)
    t.start()
    try:
        assert not done.wait(0.5)  # waits for the foreground session of another thread
    finally:
        fg.close()
    assert done.wait(5)
    t.join(5)
    assert raster.PDFIUM_LOCK._fg_waiting == 0


def test_user_units_length_mismatch_warns_once_and_defaults_missing_pages(caplog, monkeypatch):
    monkeypatch.setattr(raster, "_UNITS_WARNED", type(raster._UNITS_WARNED)())
    raw = make_pdf()  # one page
    with caplog.at_level("WARNING", logger="belegtool_compress"):
        with raster.open_pdf(raw, user_units=(2.0, 3.0)) as s:  # two units for one page
            w_ok, _ = s.page_size(0)
            assert s.render(0, 36).size[0] > 0
        with raster.open_pdf(raw, user_units=(2.0, 3.0)) as s:  # same mismatch again: not logged again
            assert s.page_size(0) == (w_ok, _)
    warnings = [r for r in caplog.records if "UserUnit" in r.getMessage()]
    assert len(warnings) == 1
    with raster.open_pdf(raw, user_units=(1.0,)) as s:
        w1, _ = s.page_size(0)
    assert abs(w_ok - 2 * w1) < 1e-6  # page 0 keeps its own unit; the extra entry is ignored


def test_user_units_short_list_treats_missing_pages_as_one():
    raw = make_pdf(pages=3)
    with raster.open_pdf(raw, user_units=(2.0,)) as s:  # only page 0 has a unit
        w0, _ = s.page_size(0)
        w1, _ = s.page_size(1)
        w2, _ = s.page_size(2)
        assert s.render(2, 36).size[0] > 0
    with raster.open_pdf(raw, user_units=(1.0,)) as s:
        base = s.page_size(1)[0]
    assert abs(w0 - 2 * base) < 1e-6
    assert abs(w1 - base) < 1e-6 and abs(w2 - base) < 1e-6


def test_units_warned_is_bounded(monkeypatch):
    monkeypatch.setattr(raster, "_UNITS_WARNED", type(raster._UNITS_WARNED)())
    raw = make_pdf()
    for i in range(raster._UNITS_WARNED_MAX + 20):
        with raster.open_pdf(raw, user_units=(1.0 + i, 2.0)):
            pass
    assert len(raster._UNITS_WARNED) == raster._UNITS_WARNED_MAX


def test_units_warned_key_holds_units_tuple(monkeypatch):
    monkeypatch.setattr(raster, "_UNITS_WARNED", type(raster._UNITS_WARNED)())
    with raster.open_pdf(make_pdf(), user_units=(2.0, 3.0)):
        pass
    assert (2, 1, (2.0, 3.0)) in raster._UNITS_WARNED
