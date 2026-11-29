# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
import io
from concurrent.futures import Future
from dataclasses import replace

import pytest
from PIL import Image

from belegtool_compress import compress as cpb
from belegtool_compress import cpu
from helpers import create_valid_pdf


class _PendingPool:
    """Runs the first submitted chunk inline (it fails) and leaves the rest pending forever."""

    def __init__(self):
        self.futures = []

    def submit(self, fn, *args):
        f = Future()
        if not self.futures:
            try:
                f.set_result(fn(*args))
            except BaseException as e:
                f.set_exception(e)
        self.futures.append(f)
        return f


def test_parallel_failure_cancels_pending_siblings(monkeypatch):
    """Any exception from fut.result() (not only CompressionCancelled) cancels the queued chunks."""
    data = create_valid_pdf(pages=4)
    pool = _PendingPool()

    def failing_chunk(input_bytes, indices, *args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cpb, "_render_chunk", failing_chunk)
    monkeypatch.setattr(cpb, "_get_compress_pool", lambda: pool)
    monkeypatch.setattr(cpb, "_PARALLEL_MIN_PAGES", 1)
    monkeypatch.setattr(cpu, "worker_count", lambda: 4)
    with pytest.raises(RuntimeError, match="boom"):
        cpb._render_pdf_as_images(data, dpi=72, method="jpg")
    assert len(pool.futures) == 4
    assert all(f.cancelled() for f in pool.futures[1:]), "queued chunks must be cancelled"


def test_failing_chunk_stops_running_siblings_without_cancel(monkeypatch):
    """With cancel=None, a failure in one chunk must make already-running siblings stop early.

    Deterministic: every sibling records whether it was stopped by the cancel predicate
    (not by running out its own deadline), instead of counting loop iterations.
    """
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    data = create_valid_pdf(pages=4)
    pool = ThreadPoolExecutor(max_workers=4)
    started = {i: threading.Event() for i in range(4)}
    stopped_by_cancel = {}
    deadline_s = 10.0  # safety net only; a correct implementation never gets near it

    def chunk(input_bytes, indices, dpi, method, config, pil_mode, cancel=None, user_units=None):
        idx = indices[0]
        started[idx].set()
        if idx == 0:
            # fail only once every other chunk is running, so the siblings are truly in flight
            for other in (1, 2, 3):
                if not started[other].wait(timeout=deadline_s):
                    pytest.fail(f"chunk {other} never started")
            raise RuntimeError("boom")
        end = time.monotonic() + deadline_s
        while time.monotonic() < end:
            if cancel is not None and cancel():
                stopped_by_cancel[idx] = True
                raise cpb.CompressionCancelled()
            time.sleep(0.001)  # pacing only; ordering is established by the events above
        stopped_by_cancel[idx] = False
        return []

    monkeypatch.setattr(cpb, "_render_chunk", chunk)
    monkeypatch.setattr(cpb, "_get_compress_pool", lambda: pool)
    monkeypatch.setattr(cpb, "_PARALLEL_MIN_PAGES", 1)
    monkeypatch.setattr(cpu, "worker_count", lambda: 4)
    try:
        with pytest.raises(RuntimeError, match="boom"):
            cpb._render_pdf_as_images(data, dpi=72, method="jpg")
    finally:
        pool.shutdown(wait=True)
    assert stopped_by_cancel.keys() == {1, 2, 3}, f"every sibling must have run: {stopped_by_cancel}"
    assert all(stopped_by_cancel.values()), f"siblings were not stopped by cancel: {stopped_by_cancel}"


def test_failing_chunk_stops_later_chunks_before_slow_chunk_finishes(monkeypatch):
    """Chunk 0 is slow and only finishes once the later chunks have observed the stop.

    The stop must come from the failure itself (done-callback), not from the consumer loop
    reaching chunk 0 in submission order, which would deadlock here until the safety timeout.
    """
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    data = create_valid_pdf(pages=4)
    pool = ThreadPoolExecutor(max_workers=4)
    running = {i: threading.Event() for i in range(4)}
    siblings_stopped = {i: threading.Event() for i in (2, 3)}
    slow_chunk_released_by_test = []
    deadline_s = 10.0  # safety net only; a correct implementation never gets near it

    def chunk(input_bytes, indices, dpi, method, config, pil_mode, cancel=None, user_units=None):
        idx = indices[0]
        running[idx].set()
        if idx == 0:
            # slow chunk: stays running until the later chunks have seen the stop
            released = all(siblings_stopped[i].wait(timeout=deadline_s) for i in (2, 3))
            slow_chunk_released_by_test.append(released)
            return []
        if idx == 1:
            for other in (0, 2, 3):
                assert running[other].wait(timeout=deadline_s), f"chunk {other} never started"
            raise RuntimeError("boom")
        end = time.monotonic() + deadline_s
        while not cancel():
            if time.monotonic() > end:
                raise AssertionError(f"chunk {idx} was never told to stop")
            time.sleep(0.001)  # pacing only; ordering is established by the events above
        siblings_stopped[idx].set()
        raise cpb.CompressionCancelled()

    monkeypatch.setattr(cpb, "_render_chunk", chunk)
    monkeypatch.setattr(cpb, "_get_compress_pool", lambda: pool)
    monkeypatch.setattr(cpb, "_PARALLEL_MIN_PAGES", 1)
    monkeypatch.setattr(cpu, "worker_count", lambda: 4)
    try:
        with pytest.raises(RuntimeError, match="boom"):
            cpb._render_pdf_as_images(data, dpi=72, method="jpg")
    finally:
        pool.shutdown(wait=True)
    assert slow_chunk_released_by_test == [True], (
        "later chunks did not stop before the slow chunk finished (stop was not set from the failure)")


def test_compress_pdf_bytes_returns_unreadable_input_unchanged():
    """Per its docstring, an unreadable source is returned byte-for-byte (RasterError swallowed)."""
    assert cpb.compress_pdf_bytes(b"junk") == b"junk"


def test_unknown_method_raises_value_error_up_front():
    data = create_valid_pdf(pages=1)
    with pytest.raises(ValueError):
        cpb.compress_pdf_bytes(data, method="bogus")
    bad = replace(cpb.DEFAULT_CONFIG, methods=("bogus",))
    with pytest.raises(ValueError):
        cpb.compress_all_methods(data, config=bad)
    # validated before the source is even parsed
    with pytest.raises(ValueError):
        cpb.compress_all_methods(b"junk", config=bad)


def test_render_dpi_never_drops_below_one(monkeypatch):
    """A very wide page scaled down to max_width_pt must not yield dpi 0."""
    seen = []

    class FakeDoc:
        def page_size(self, index):
            return 100_000.0, 100.0  # scale factor ~0.00595 -> int(dpi*scale) == 0

        def render(self, index, dpi, gray=False):
            seen.append(dpi)
            return Image.new("L", (4, 4))

    cpb._render_one_page(FakeDoc(), 0, 1, "png", cpb.DEFAULT_CONFIG, "L")
    assert seen and seen[0] >= 1


def test_compress_all_methods_honors_config_dpi(monkeypatch):
    data = create_valid_pdf(pages=1)
    seen = []

    def fake_render(input_bytes, dpi, method, config=None, cancel=None, user_units=None):
        seen.append(dpi)
        return input_bytes

    monkeypatch.setattr(cpb, "_render_pdf_as_images", fake_render)
    cfg = replace(cpb.DEFAULT_CONFIG, dpi=77, methods=("jpg",))
    cpb.compress_all_methods(data, dpi=200, config=cfg)  # config.dpi wins when config is given
    assert seen == [77]
    seen.clear()
    cpb.compress_all_methods(data, dpi=90)               # dpi arg used when no config
    assert seen and set(seen) == {90}
