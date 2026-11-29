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


def test_del_closes_document_under_lock():
    log = []
    sess = raster._PdfiumSession(make_pdf(), background=False)
    sess._pdf = _Recorder(sess._pdf, log)
    del sess
    gc.collect()
    assert log == [True]  # close() ran while the lock was held
    assert raster.PDFIUM_LOCK._busy is False
    assert raster.PDFIUM_LOCK._fg_waiting == 0
