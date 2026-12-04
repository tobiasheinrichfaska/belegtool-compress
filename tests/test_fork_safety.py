# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""R10-1: after ``os.fork()`` (also ``multiprocessing`` start method "fork", the Linux default on 3.12/3.13) the
child inherits the compress pool object and the pdfium lock state of the parent, but NOT the pool's threads and not
the thread that held the lock. Without a reset the child blocks forever. Every test runs the child under a hard
deadline in THIS process (``os.waitpid`` polling + SIGKILL), so a regression fails instead of hanging the suite
(no ``pytest-timeout`` needed)."""
import os
import signal
import sys
import threading
import time

import pytest

from belegtool_compress import compress as C
from belegtool_compress import cpu, raster
from synth import make_pdf

pytestmark = [
    pytest.mark.skipif(not hasattr(os, "fork") or sys.platform == "win32", reason="needs os.fork"),
    # CPython 3.12+ warns when a multi-threaded process forks (the point of these tests); ``-W error`` must not turn it into a failure
    pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning"),
]

DEADLINE_S = 40


def _run_in_child(fn):
    """Fork, run ``fn()`` in the child (exit 0 on success, 3 on exception), return the exit code, or None on timeout."""
    pid = os.fork()
    if pid == 0:  # child: never return into pytest
        code = 3
        try:
            fn()
            code = 0
        except BaseException:
            code = 3
        finally:
            os._exit(code)
    end = time.monotonic() + DEADLINE_S
    while time.monotonic() < end:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status)
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    return None


def _big_pdf():
    return make_pdf(pages=C._PARALLEL_MIN_PAGES + 10, rects=[(i % 500, i % 700, 10, 10, (.1, .2, .3)) for i in range(60)])


def test_child_compresses_after_the_parent_created_the_pool(monkeypatch):
    """A parent that already compressed a large document owns a live pool; the forked child must still finish."""
    monkeypatch.setenv("BELEG_WORKERS", "3")
    data = _big_pdf()
    cfg = C.CompressionConfig(methods=("jpg",))
    assert "jpg" in C.compress_all_methods(data, 72, config=cfg)
    assert C._compress_pool is not None, "the parent must own a pool for this test to mean anything"

    def child():
        assert C._compress_pool is None, "pool object of the parent was inherited"
        assert "jpg" in C.compress_all_methods(data, 72, config=cfg)

    assert _run_in_child(child) == 0, "child hung (None) or failed"


def test_child_can_open_a_pdf_while_a_parent_thread_held_the_pdfium_lock():
    """fork() while another thread is inside a pdfium call: the child never sees that thread again."""
    data = make_pdf(pages=1)
    held, done = threading.Event(), threading.Event()

    def worker():
        raster._LOCK.acquire()
        held.set()
        done.wait(30)
        raster._LOCK.release()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    assert held.wait(5)
    try:
        def child():
            with raster.open_pdf(data) as s:
                assert s.page_count == 1
                s.render(0, 50)

        assert _run_in_child(child) == 0, "child hung (None) or failed"
    finally:
        done.set()
        t.join(5)


def test_child_does_not_block_on_a_lock_the_parent_held_at_fork():
    """The pdfium lock / counter lock / UserUnit cache lock / sampler lock may be held by a thread that does not exist in
    the child; all of them are re-created."""
    held, done = threading.Event(), threading.Event()

    def holder():
        with raster._LOCK, raster._fg_mu, raster._UU_LOCK, cpu.default_sampler._lock:
            held.set()
            done.wait(30)

    t = threading.Thread(target=holder, daemon=True)
    t.start()
    assert held.wait(5)
    try:
        def child():
            with raster._pdfium_call(False):
                pass
            raster._user_units(b"%PDF-1.4 UserUnit")
            cpu.default_sampler._reader = lambda: (1, 2, 3)  # the Linux reader returns before taking the lock
            cpu.default_sampler.load()

        assert _run_in_child(child) == 0, "child hung (None) or failed"
    finally:
        done.set()
        t.join(5)


def test_parent_state_is_untouched_by_the_fork_handlers():
    """The reset runs in the CHILD only: the parent's lock, pool and counters are exactly as before the fork."""
    with raster._fg_mu:
        raster._fg += 1
    try:
        before = (raster._LOCK, raster._fg_mu, raster._fg, C._compress_pool, C._compress_pool_lock)
        assert _run_in_child(lambda: None) == 0
        after = (raster._LOCK, raster._fg_mu, raster._fg, C._compress_pool, C._compress_pool_lock)
        assert after == before and raster._fg == 1
    finally:
        raster._unregister_fg()


def test_the_child_starts_with_a_fresh_counter_and_no_parked_documents():
    """A foreground call of another parent thread (counted) and a parked document do not exist in the child: the
    counter restarts at zero (background work is not held back), the parked list is empty."""
    data = make_pdf(pages=1)
    with raster._fg_mu:
        raster._fg += 1
    raster._DEFERRED.append(object())
    try:
        def child():
            assert raster._fg == 0 and not raster._DEFERRED
            with raster.open_pdf(data, background=False) as t:
                assert raster._fg == 0  # registered per call, not per session
            assert raster._fg == 0

        assert _run_in_child(child) == 0
        assert raster._fg == 1 and len(raster._DEFERRED) == 1
    finally:
        raster._unregister_fg()
        raster._DEFERRED.clear()


def test_multiprocessing_fork_context_after_a_parent_compression(monkeypatch):
    """The documented trap: ``multiprocessing.get_context("fork").Pool`` after the parent compressed a large PDF."""
    import multiprocessing as mp
    monkeypatch.setenv("BELEG_WORKERS", "3")
    data = _big_pdf()
    cfg = C.CompressionConfig(methods=("jpg",))
    C.compress_all_methods(data, 72, config=cfg)
    ctx = mp.get_context("fork")
    pool = ctx.Pool(1)
    try:
        res = pool.apply_async(_mp_job, (data,))
        try:
            assert res.get(DEADLINE_S) == ["jpg"]
        except mp.TimeoutError:
            pytest.fail("multiprocessing fork child hung")
    finally:
        pool.terminate()
        pool.join()


def _mp_job(data):
    return list(C.compress_all_methods(data, 72, config=C.CompressionConfig(methods=("jpg",))))
