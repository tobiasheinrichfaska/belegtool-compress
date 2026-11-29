# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Deterministic guards for the mutants that survived the round-5 mutation run (each docstring names the
behaviour it pins). No PyMuPDF needed."""
import gc
import io
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor

import pikepdf
import pytest
from PIL import Image

from belegtool_compress import compress as C
from belegtool_compress import cpu, pdfinfo, raster


def _pdf(pages=1, size=(200, 200)) -> bytes:
    pdf = pikepdf.Pdf.new()
    for _ in range(pages):
        pdf.add_blank_page(page_size=size)
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


# --- compress_pdf_bytes / compress_all_methods ----------------------------------------------------

def test_compress_pdf_bytes_equal_size_result_returns_the_input(monkeypatch):
    """A re-encoded result that is exactly as large as the input is NOT 'smaller': the input is returned."""
    a, b = _pdf(1, (200, 200)), _pdf(1, (300, 300))
    n = max(len(a), len(b))
    a, b = a + b"\n" * (n - len(a)), b + b"\n" * (n - len(b))   # trailing newlines keep both valid PDFs
    assert len(a) == len(b) and a != b
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda *x, **k: b)
    monkeypatch.setattr(C, "reencode_pdf_structure", lambda data: data)
    assert C.compress_pdf_bytes(a) == a
    monkeypatch.setattr(C, "_render_pdf_as_images", lambda *x, **k: b[:-1] if b.endswith(b"\n") else b)
    assert C.compress_pdf_bytes(a) == b[:-1]   # one byte smaller IS taken


def test_zero_page_source_is_nothing_to_do_even_when_strict():
    out = io.BytesIO()
    pikepdf.Pdf.new().save(out)
    res = C.compress_all_methods(out.getvalue(), strict=True)   # must not raise CompressionFailed
    assert res == {} and res.errors == {}


def test_method_exception_without_text_is_reported_by_its_type(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError()

    monkeypatch.setattr(C, "_render_pdf_as_images", boom)
    res = C.compress_all_methods(_pdf(), config=C.CompressionConfig(methods=("jpg",)))
    assert res.errors == {"jpg": "RuntimeError"}


def test_page_exception_without_text_is_reported_by_its_type(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError()

    monkeypatch.setattr(C, "_render_one_page", boom)
    res = C.compress_all_methods(_pdf(2), config=C.CompressionConfig(methods=("jpg",)))
    assert "RuntimeError" in res.errors["jpg"]


def test_cancel_is_checked_before_the_structural_method_too():
    with pytest.raises(C.CompressionCancelled):
        C.compress_all_methods(_pdf(), config=C.CompressionConfig(methods=("pikepdf",)), cancel=lambda: True)


class _InlinePool:
    def __init__(self):
        self.submits = 0

    def submit(self, fn, *a, **k):
        self.submits += 1
        f = Future()
        f.set_result(fn(*a, **k))
        return f


@pytest.mark.parametrize("pages, parallel", [(49, False), (50, True), (51, True)])
def test_the_pool_starts_exactly_at_50_pages(monkeypatch, pages, parallel):
    pool, ram_checks = _InlinePool(), []
    monkeypatch.setattr(cpu, "worker_count", lambda *a, **k: 3)
    monkeypatch.setattr(C, "_get_compress_pool", lambda: pool)
    monkeypatch.setattr(C, "_ram_limited_workers", lambda s, w, n, d, c: ram_checks.append(n) or w)
    monkeypatch.setattr(C, "_render_chunk", lambda inp, idx, *a, **k: [(i, b"x", 1.0, 1.0) for i in idx])
    monkeypatch.setattr(C, "_assemble_pdf", lambda rendered: b"%PDF")
    assert C._PARALLEL_MIN_PAGES == 50
    C._render_pdf_as_images(_pdf(pages, (50, 50)), dpi=72, method="jpg")
    assert (pool.submits > 0) is parallel
    assert (ram_checks == [pages]) is parallel and (ram_checks == []) is (not parallel)


@pytest.mark.parametrize("n, k", [(10, 3), (7, 4), (100, 4), (50, 3), (3, 3), (1, 4)])
def test_contiguous_chunks_split_into_at_most_k_parts_covering_every_page_once(n, k):
    chunks = C._contiguous_chunks(n, k)
    assert 1 <= len(chunks) <= k
    assert [i for ch in chunks for i in ch] == list(range(n))
    if (n, k) in ((10, 3), (7, 4), (100, 4)):
        assert len(chunks) == k


def test_png_compress_level_is_honoured():
    class Doc:
        def page_size(self, i):
            return (256.0, 256.0)

        def render(self, i, dpi, gray=False):
            return Image.linear_gradient("L").convert("RGB")

    sizes = {}
    for level in (0, 9):
        img, _w, _h = C._render_one_page(Doc(), 0, 72, "png", C.CompressionConfig(png_compress_level=level), "L")
        sizes[level] = len(img)
    assert sizes[9] < sizes[0]


def test_grey_png_with_a_transparent_index_is_flattened_onto_white():
    im = Image.new("L", (40, 40), 128)
    im.paste(0, (0, 0, 20, 40))                      # left half = the transparent value
    buf = io.BytesIO()
    im.save(buf, format="PNG", transparency=0)
    with Image.open(io.BytesIO(buf.getvalue())) as chk:
        assert "transparency" in chk.info and chk.mode == "L"
    data = C._assemble_pdf([(0, buf.getvalue(), 40.0, 40.0)])
    with raster.open_pdf(data) as doc:
        out = doc.render(0, 72, gray=True)
    assert out.getpixel((5, 20)) == 255              # transparent -> white, not black
    assert abs(out.getpixel((35, 20)) - 128) <= 2


def test_a_failing_chunk_stops_siblings_even_with_a_cancel_predicate(monkeypatch):
    """Production passes a cancel predicate; the sibling-stop flag must then still reach running chunks."""
    seen, started = {}, [threading.Event(), threading.Event(), threading.Event()]
    pool = ThreadPoolExecutor(max_workers=4)

    def chunk(inp, indices, dpi, method, config, pil_mode, cancel=None, page_errors=None):
        which = indices[0] // 20
        started[which].set()
        if which == 0:
            assert started[1].wait(5) and started[2].wait(5)
            raise RuntimeError("chunk failed")
        end = time.time() + 5
        while time.time() < end and not cancel():
            time.sleep(0.01)
        seen[which] = cancel()
        return []

    monkeypatch.setattr(cpu, "worker_count", lambda *a, **k: 3)
    monkeypatch.setattr(cpu, "available_ram", lambda: 0)
    monkeypatch.setattr(C, "_get_compress_pool", lambda: pool)
    monkeypatch.setattr(C, "_render_chunk", chunk)
    try:
        with pytest.raises(RuntimeError, match="chunk failed"):
            C._render_pdf_as_images(_pdf(60, (50, 50)), dpi=72, method="jpg", cancel=lambda: False)
    finally:
        pool.shutdown(wait=True)
    assert seen == {1: True, 2: True}


def test_the_serial_path_renders_on_background_sessions(monkeypatch):
    real, flags = raster.open_pdf, []

    def spy(raw, background=None):
        flags.append(background)
        return real(raw, background)

    monkeypatch.setattr(raster, "open_pdf", spy)
    C._render_pdf_as_images(_pdf(2, (50, 50)), dpi=72, method="jpg")
    assert flags and all(f is True for f in flags)


# --- cpu ---------------------------------------------------------------------------------------

def test_worker_caps_local_and_remote():
    assert cpu.CAP_REMOTE == 2 and cpu.CAP_LOCAL == 4
    assert cpu.worker_count(env={}, cpu_count=16, remote=True) == 2
    assert cpu.worker_count(env={}, cpu_count=16, remote=False) == 4
    assert cpu.worker_count(env={"BELEG_WORKERS": "7"}, cpu_count=16, remote=True) == 7


def test_workers_for_ram_default_uses_the_available_ram(monkeypatch):
    monkeypatch.setattr(cpu, "available_ram", lambda: 4000)
    assert cpu.workers_for_ram(8, 1000) == 2          # (4000 // 2) // 1000
    monkeypatch.setattr(cpu, "available_ram", lambda: 0)
    assert cpu.workers_for_ram(8, 1000) == 8          # unknown RAM -> unchanged


# --- raster ------------------------------------------------------------------------------------

def test_foreground_leave_wakes_a_waiting_background_acquirer():
    lock = raster.PriorityLock()
    lock.foreground_enter()
    done = threading.Event()

    def bg():
        lock.acquire(True)
        lock.release()
        done.set()

    t = threading.Thread(target=bg, daemon=True)
    t.start()
    assert not done.wait(0.3)                        # held back while a foreground session is registered
    lock.foreground_leave()
    assert done.wait(5), "background acquirer was not woken by foreground_leave"
    t.join(5)


def test_a_leaked_foreground_session_is_released_by_garbage_collection():
    s = raster.open_pdf(_pdf(1, (50, 50)), background=False)
    del s
    gc.collect()
    done = threading.Event()

    def bg():
        raster.PDFIUM_LOCK.acquire(True)
        raster.PDFIUM_LOCK.release()
        done.set()

    threading.Thread(target=bg, daemon=True).start()
    assert done.wait(5), "a leaked foreground session starves background work"


def test_open_pdf_of_empty_bytes_says_so():
    with pytest.raises(raster.RasterError, match="leeres PDF"):
        raster.open_pdf(b"")


# --- pdfinfo -----------------------------------------------------------------------------------

def _nested(rotate_on, mediabox_on, depth):
    """Hand-written PDF: page -> `depth` intermediate /Pages nodes -> root. The attributes live on the named
    ancestor (0 = the page's direct parent). Written as text because qpdf pushes inherited attributes down
    to the pages as soon as pikepdf's page API runs (also on save), which would hide the inheritance."""
    n_nodes = depth + 1                                   # root + intermediates; object ids: 1 catalog, 2.. nodes, then page
    page_id = 2 + n_nodes
    node_ids = list(range(2, 2 + n_nodes))                # node_ids[0] = root ... node_ids[-1] = direct parent
    ancestors = list(reversed(node_ids))                  # index 0 = direct parent
    attrs = {i: "" for i in node_ids}
    attrs[ancestors[mediabox_on]] += " /MediaBox [0 0 100 200]"
    if rotate_on is not None:
        attrs[ancestors[rotate_on]] += " /Rotate 90"
    objs = {1: "<< /Type /Catalog /Pages 2 0 R >>"}
    for k, nid in enumerate(node_ids):
        kid = node_ids[k + 1] if k + 1 < len(node_ids) else page_id
        parent = "" if k == 0 else " /Parent %d 0 R" % node_ids[k - 1]
        objs[nid] = "<< /Type /Pages /Kids [%d 0 R] /Count 1%s%s >>" % (kid, parent, attrs[nid])
    objs[page_id] = "<< /Type /Page /Parent %d 0 R >>" % node_ids[-1]
    out, offsets = bytearray(b"%PDF-1.7\n"), {}
    for oid in sorted(objs):
        offsets[oid] = len(out)
        out += ("%d 0 obj\n%s\nendobj\n" % (oid, objs[oid])).encode("ascii")
    xref = len(out)
    out += ("xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)).encode("ascii")
    for oid in sorted(objs):
        out += ("%010d 00000 n \n" % offsets[oid]).encode("ascii")
    out += ("trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)).encode("ascii")
    return bytes(out)


def test_rotate_is_inherited_from_the_parent_pages_node():
    assert pdfinfo.page_dims(_nested(rotate_on=0, mediabox_on=0, depth=1)) == [(200, 100)]


def test_rotate_and_mediabox_are_inherited_through_two_levels():
    assert pdfinfo.page_dims(_nested(rotate_on=2, mediabox_on=2, depth=2)) == [(200, 100)]
    assert pdfinfo.page_dims(_nested(rotate_on=None, mediabox_on=2, depth=2)) == [(100, 200)]


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_page_size_walks_the_parent_chain_for_mediabox_and_rotate(depth):
    """qpdf pushes inherited attributes down on open, so through pikepdf the walk in ``_inherited`` is defence in
    depth; pin it directly on plain mappings (a /Parent chain ``depth`` levels deep carries MediaBox and /Rotate)."""
    node = {"/MediaBox": [0, 0, 100, 200], "/Rotate": 90}
    for _ in range(depth):
        node = {"/Parent": node}
    assert pdfinfo._page_size(node) == (200, 100)
    assert pdfinfo._inherited(node, "/Rotate") == 90
    assert pdfinfo._inherited(node, "/Nope") is None


def test_a_parent_cycle_terminates():
    a, b = {}, {}
    a["/Parent"], b["/Parent"] = b, a
    assert pdfinfo._inherited(a, "/Rotate") is None
