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
