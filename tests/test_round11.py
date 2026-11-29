# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Round 11, R11-1: no lost wake-up in the priority lock's wait loop (a leave queued by a finalizer while the waiter
holds ``_cv`` was only applied by the next lock operation of anybody)."""
import gc
import threading

import pytest

from belegtool_compress import raster
from synth import make_pdf


def _leak_cyclic_foreground_session(data: bytes) -> None:
    s = raster.open_pdf(data, background=False)  # never closed; cyclic so only the GC finalizes it
    s.cycle = s


def _within_deadline(fn, seconds=15) -> bool:
    t = threading.Thread(target=fn, daemon=True)
    t.start()
    t.join(seconds)
    return not t.is_alive()


def _unstick(lock) -> None:
    """Let a (regressed) waiter go so a failing test does not leave a thread blocked forever."""
    with lock._cv:
        lock._pending.clear()
        lock._fg_waiting = 0
        lock._cv.notify_all()


# --------------------------------------------------------------------------- R11-1: no lost wake-up

@pytest.mark.usefixtures("no_auto_gc")
def test_gc_finalizing_a_leaked_session_right_before_the_wait_does_not_strand_the_waiter(monkeypatch):
    """R11-1: the GC finalizes the leaked foreground session on the waiter's own thread while it holds ``_cv``
    right before ``wait()``: the leave is only queued. The wait loop used to sleep without ever draining it."""
    lock = raster.PriorityLock()
    monkeypatch.setattr(raster, "PDFIUM_LOCK", lock)
    _leak_cyclic_foreground_session(make_pdf(pages=1))
    assert lock._fg_waiting == 1
    real_wait = lock._cv.wait
    fired = []

    def wait(timeout=None):
        if not fired:
            fired.append(1)
            gc.collect()  # runs the finalizer inside the critical section: queued, not applied
            assert list(lock._pending) == [lock._epoch] and lock._fg_waiting == 1
        return real_wait(2 if timeout is None else min(timeout, 2))

    lock._cv.wait = wait
    done = threading.Event()

    def background():
        lock.acquire(True)
        done.set()
        lock.release()

    threading.Thread(target=background, daemon=True).start()
    try:
        assert done.wait(8), "a finalized foreground session left the background acquirer asleep (lost wake-up)"
    finally:
        _unstick(lock)
    assert lock._fg_waiting == 0 and not lock._pending


def test_a_leave_queued_while_the_waiter_is_about_to_wait_is_found_by_the_bounded_wait():
    """The window no drain can close: a leave queued after the waiter's last ``_pending`` check (the finalizer's
    try-acquire fails because the waiter holds ``_cv``) and before ``wait()`` releases ``_cv``. Simulated by queueing
    without any notify: the bounded wait must pick it up."""
    lock = raster.PriorityLock()
    lock.foreground_enter()
    done = threading.Event()

    def background():
        lock.acquire(True)
        done.set()
        lock.release()

    threading.Thread(target=background, daemon=True).start()
    assert not done.wait(0.4)  # really waiting behind the foreground registration
    lock._pending.append(lock._epoch)  # a finalizer's queued leave: NO notify
    try:
        assert done.wait(8), "the waiter never re-checked the pending queue"
    finally:
        _unstick(lock)
    assert lock._fg_waiting == 0


def test_stress_leaked_sessions_forced_gc_and_background_workers_all_finish():
    """Threads that leak foreground sessions, a thread that forces the GC all the time and background acquirers:
    nothing may hang, and once the dust settles no registration is left behind (hard deadline)."""
    lock = raster.PriorityLock()
    stop = threading.Event()
    errors = []

    class Leak:  # finalizer path identical to ``_PdfiumSession.__del__``; cyclic, so only the GC finalizes it
        def __init__(self, epoch):
            self.epoch = epoch
            self.cycle = self

        def __del__(self):
            lock.foreground_leave_nowait(self.epoch)

    def leaker():
        try:
            for _ in range(60):
                Leak(lock.foreground_enter())
        except Exception as e:  # pragma: no cover
            errors.append(e)

    def collector():
        while not stop.is_set():
            gc.collect()

    def worker(background):
        try:
            for _ in range(200):
                lock.acquire(background)
                lock.release()
        except Exception as e:  # pragma: no cover
            errors.append(e)

    workers = [threading.Thread(target=leaker, daemon=True) for _ in range(3)]
    workers += [threading.Thread(target=worker, args=(i % 2 == 0,), daemon=True) for i in range(6)]
    gc_thread = threading.Thread(target=collector, daemon=True)
    gc_thread.start()
    for t in workers:
        t.start()
    try:
        for t in workers:
            t.join(30)
        assert not any(t.is_alive() for t in workers), "lock operations hung under leaked sessions + forced GC"
    finally:
        stop.set()
        gc_thread.join(5)
        if any(t.is_alive() for t in workers):
            _unstick(lock)
    assert not errors
    gc.collect()
    lock._flush()
    assert lock._fg_waiting == 0 and not lock._pending
    assert _within_deadline(lambda: (lock.acquire(True), lock.release()), 10)
