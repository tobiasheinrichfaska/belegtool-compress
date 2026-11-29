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
    """With cancel=None, a failure in one chunk must make already-running siblings stop early."""
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    data = create_valid_pdf(pages=4)
    pool = ThreadPoolExecutor(max_workers=4)
    barrier = threading.Barrier(4)
    iterations = {}

    def chunk(input_bytes, indices, dpi, method, config, pil_mode, cancel=None):
        barrier.wait(timeout=5)  # all four chunks are running before any fails
        if indices[0] == 0:
            raise RuntimeError("boom")
        n = 0
        for _ in range(500):
            if cancel is not None and cancel():
                iterations[indices[0]] = n
                raise cpb.CompressionCancelled()
            n += 1
            time.sleep(0.01)
        iterations[indices[0]] = n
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
    assert set(iterations) == {1, 2, 3}, "every sibling must have observed the stop"
    assert all(n < 100 for n in iterations.values()), f"siblings kept running: {iterations}"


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

    def fake_render(input_bytes, dpi, method, config=None, cancel=None):
        seen.append(dpi)
        return input_bytes

    monkeypatch.setattr(cpb, "_render_pdf_as_images", fake_render)
    cfg = replace(cpb.DEFAULT_CONFIG, dpi=77, methods=("jpg",))
    cpb.compress_all_methods(data, dpi=200, config=cfg)  # config.dpi wins when config is given
    assert seen == [77]
    seen.clear()
    cpb.compress_all_methods(data, dpi=90)               # dpi arg used when no config
    assert seen and set(seen) == {90}
