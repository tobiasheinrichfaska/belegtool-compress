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

def test_a_failed_foreground_enter_does_not_unregister_what_it_never_registered(monkeypatch):
    """R12-2: ``_fg`` was set BEFORE ``foreground_enter()`` returned; an (asynchronous) exception raised inside it before
    the registration was counted left a half-built session whose ``__del__`` subtracted a registration it never made:
    ``_fg_waiting == -1`` is truthy, so every background acquirer waited forever."""
    lock = raster.PriorityLock()
    monkeypatch.setattr(raster, "PDFIUM_LOCK", lock)

    def interrupted():
        raise KeyboardInterrupt()  # stands for any exception delivered before the registration was counted

    monkeypatch.setattr(lock, "foreground_enter", interrupted)
    try:
        raster.open_pdf(make_pdf(pages=1), background=False)
    except KeyboardInterrupt:
        pass
    else:  # pragma: no cover
        pytest.fail("the injected exception was swallowed")
    gc.collect()
    lock._flush()
    assert lock._fg_waiting == 0 and not lock._pending
    assert _background_can_acquire(lock), "a background acquirer is starved by a registration that was never made"


@pytest.mark.parametrize("leave", ["blocking", "nowait", "nowait_epoch_none_blocking"])
def test_an_unmatched_leave_cannot_drive_the_counter_negative(leave):
    """Defence in depth: whatever bug produces an unmatched leave, ``_fg_waiting`` stays >= 0 so background work is
    not blocked for good (a negative count is truthy)."""
    lock = raster.PriorityLock()
    if leave == "blocking":
        lock.foreground_leave(lock._epoch)
    elif leave == "nowait":
        lock.foreground_leave_nowait(lock._epoch)
    else:
        lock.foreground_leave(None)
    assert lock._fg_waiting == 0
    assert _background_can_acquire(lock)


def test_a_matched_leave_after_an_unmatched_one_is_still_counted():
    lock = raster.PriorityLock()
    lock.foreground_leave(lock._epoch)  # unmatched: clamped
    epoch = lock.foreground_enter()
    assert lock._fg_waiting == 1
    lock.foreground_leave(epoch)
    assert lock._fg_waiting == 0
