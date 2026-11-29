# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Parallel compression must match the sequential path exactly (same per-page
content, same order) and actually use multiple workers. The legacy fixtures are
all <8 pages (below _PARALLEL_MIN_PAGES), so this is the only test exercising the
multi-worker code path."""

import hashlib
import threading

import pytest

from belegtool_compress import compress as C

fitz = pytest.importorskip("fitz")


def _make_pdf(n_pages: int) -> bytes:
    doc = fitz.open()
    for i in range(n_pages):
        page = doc.new_page(width=300, height=400)
        # distinct content per page so a mis-ordered assembly is detectable
        page.insert_text((40, 80 + (i % 5) * 30), f"PAGE {i + 1} of {n_pages}")
    data = doc.tobytes()
    doc.close()
    return data


def _page_hashes(pdf_bytes: bytes):
    """Visual content hash per page — immune to any PDF-container nondeterminism."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        return [hashlib.md5(doc[i].get_pixmap(dpi=72).tobytes("png")).hexdigest()
                for i in range(doc.page_count)]
    finally:
        doc.close()


def test_parallel_matches_sequential_content_and_order(monkeypatch):
    data = _make_pdf(12)
    monkeypatch.setattr(C.cpu, "worker_count", lambda: 4)

    # forced-sequential reference (raise the floor above the page count)
    monkeypatch.setattr(C, "_PARALLEL_MIN_PAGES", 10_000)
    seq = C._render_pdf_as_images(data, dpi=100, method="jpg")

    # parallel (floor back to default)
    monkeypatch.setattr(C, "_PARALLEL_MIN_PAGES", 8)
    par = C._render_pdf_as_images(data, dpi=100, method="jpg")

    assert fitz.open(stream=par, filetype="pdf").page_count == 12
    assert _page_hashes(par) == _page_hashes(seq)  # identical content, identical order


def test_parallel_uses_multiple_workers(monkeypatch):
    data = _make_pdf(12)
    monkeypatch.setattr(C.cpu, "worker_count", lambda: 4)
    monkeypatch.setattr(C, "_PARALLEL_MIN_PAGES", 8)

    seen = set()
    lock = threading.Lock()
    orig = C._render_one_page

    def spy(*args, **kwargs):
        with lock:
            seen.add(threading.current_thread().name)
        return orig(*args, **kwargs)

    monkeypatch.setattr(C, "_render_one_page", spy)
    C._render_pdf_as_images(data, dpi=100, method="jpg")

    pool_threads = [n for n in seen if "compress-pool" in n]
    assert len(pool_threads) >= 2  # genuinely spread across workers


def test_small_pdf_stays_sequential(monkeypatch):
    """Below the floor: rendered inline on the calling thread (no pool)."""
    data = _make_pdf(3)
    monkeypatch.setattr(C.cpu, "worker_count", lambda: 4)
    seen = set()
    orig = C._render_one_page

    def spy(*args, **kwargs):
        seen.add(threading.current_thread().name)
        return orig(*args, **kwargs)

    monkeypatch.setattr(C, "_render_one_page", spy)
    C._render_pdf_as_images(data, dpi=100, method="jpg")
    assert all("compress-pool" not in n for n in seen)  # never touched the pool


def test_compression_cancels_mid_run():
    """cancel() going True mid-run raises CompressionCancelled out of the page loop."""
    data = _make_pdf(6)
    state = {"n": 0}

    def cancel():
        state["n"] += 1
        return state["n"] >= 3  # let it start, then cancel

    with pytest.raises(C.CompressionCancelled):
        C.compress_all_methods(data, dpi=100, cancel=cancel)


def test_cancellation_propagates_from_parallel_branch(monkeypatch):
    """A chunk raising CompressionCancelled propagates out of the parallel (>=50-page)
    branch within bounded time, and the remaining sibling futures are cancelled (C-4)."""
    import time

    data = _make_pdf(60)  # above _PARALLEL_MIN_PAGES → parallel branch
    monkeypatch.setattr(C.cpu, "worker_count", lambda: 4)

    started = []
    orig = C._render_chunk

    def slow_or_cancel(input_bytes, indices, *args, **kwargs):
        started.append(tuple(indices[:1]))
        # the first chunk cancels immediately; later chunks would sleep long
        if indices and indices[0] == 0:
            raise C.CompressionCancelled()
        time.sleep(2)  # if a sibling were awaited to completion the test would block
        return orig(input_bytes, indices, *args, **kwargs)

    monkeypatch.setattr(C, "_render_chunk", slow_or_cancel)

    t0 = time.time()
    with pytest.raises(C.CompressionCancelled):
        C._render_pdf_as_images(data, dpi=100, method="jpg")
    assert time.time() - t0 < 1.5  # propagated promptly; siblings not awaited


def _run_with_timeout(fn, timeout=30):
    out = {}

    def target():
        try:
            out["v"] = fn()
        except BaseException as e:  # noqa: BLE001
            out["e"] = e

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), "deadlock: did not finish in time"
    if "e" in out:
        raise out["e"]
    return out["v"]


def test_foreground_session_held_does_not_deadlock_and_skips_pool(monkeypatch):
    from belegtool_compress import raster
    data = _make_pdf(60)  # above _PARALLEL_MIN_PAGES
    monkeypatch.setattr(C.cpu, "worker_count", lambda: 4)
    seen = set()
    orig = C._render_one_page

    def spy(*a, **k):
        seen.add(threading.current_thread().name)
        return orig(*a, **k)

    monkeypatch.setattr(C, "_render_one_page", spy)

    def scenario():
        with raster.open_pdf(data, background=False):
            assert raster.current_thread_holds_foreground()
            C.compress_all_methods(data, dpi=100)  # must return (may offer no smaller candidate)
            return C._render_pdf_as_images(data, dpi=100, method="jpg")

    result = _run_with_timeout(scenario)
    assert fitz.open(stream=result, filetype="pdf").page_count == 60
    assert all("compress-pool" not in n for n in seen)
    assert not raster.current_thread_holds_foreground()
    # without a held session the pool is used
    seen.clear()
    _run_with_timeout(lambda: C._render_pdf_as_images(data, dpi=100, method="jpg"))
    assert any("compress-pool" in n for n in seen)
