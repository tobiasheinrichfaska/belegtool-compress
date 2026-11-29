# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
from PIL import Image
import concurrent.futures
import hashlib
import io
import logging
import math
import numbers
import operator
import os
import threading
from dataclasses import dataclass
from typing import Optional, Tuple
from pypdf import PdfReader, PdfWriter
import pikepdf

from belegtool_compress import cpu, raster
from belegtool_compress.pixels import capped_dpi_for_size

logger = logging.getLogger("belegtool_compress")


RENDER_METHODS = ("jpg", "jpg_color", "png")
ALL_METHODS = RENDER_METHODS + ("pikepdf",)


def _check_input(data) -> bytes:
    """Programmer error: the PDF must be bytes-like (``bytes``/``bytearray``/``memoryview``).

    Returns the data as an exact ``bytes`` object (a no-op for ``bytes``): callers use it from then on, so a
    ``bytearray`` is never handed back as a "result" and a multi-byte-item ``memoryview`` is measured in bytes."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"PDF-Daten muessen bytes sein, nicht {type(data).__name__}")
    return bytes(data)


def _check_dpi(dpi) -> None:
    """``dpi`` must be a finite real number > 0 (numpy scalars included; bool, NaN, inf, strings are refused)."""
    try:
        ok = isinstance(dpi, numbers.Real) and not isinstance(dpi, bool) and dpi > 0 and math.isfinite(dpi)
    except OverflowError:  # an int beyond float range
        ok = False
    if not ok:
        raise ValueError(f"dpi muss eine endliche Zahl > 0 sein, nicht {dpi!r}")


@dataclass(frozen=True)
class CompressionConfig:
    """Central configuration for all PDF compression parameters.

    All hard-coded constants that previously lived scattered across
    compress_pdf_bytes.py are collected here.  The defaults reproduce
    the historical behaviour exactly so that existing callers are
    unaffected.

    Attributes:
        dpi: Default render DPI for image-based methods (jpg / png).
        jpeg_quality: JPEG quality (1–100; Pillow advises against values above 95).  Higher = better
            quality, larger file.
        png_compress_level: PNG deflate level (-1–9; -1 = zlib default, 0 = stored).
        colorspace: Colorspace string.  "gray" = grayscale (smaller),
            "rgb" = colour (larger but faithful).
        max_long_edge_pt: Pages whose displayed LONG edge exceeds this (default 1240 pt, a little above
            A3) are scaled down, aspect kept, so the long edge equals it. A4/A3, landscape and /Rotate 90
            pages keep their physical size; only truly oversized sheets shrink. None disables it.
        max_width_pt: Legacy displayed-width clamp, kept for source compatibility and OFF by default
            (None). When set, pages wider than this are scaled to this width in addition to the
            long-edge cap (the old default of 595 shrank every landscape page to 595 x 420 pt).
        methods: Tuple of method keys tried by compress_all_methods.
    """
    dpi: int = 150
    jpeg_quality: int = 60        # grayscale JPEG ("jpg")
    jpeg_quality_color: int = 75  # colour JPEG ("jpg_color") — a touch higher
    png_compress_level: int = 6
    colorspace: str = "gray"
    max_long_edge_pt: Optional[float] = 1240.0   # ~A3 long edge (1191 pt) + margin
    max_width_pt: Optional[float] = None         # legacy width clamp (was 595.0), off by default
    # "jpg"/"png" render grayscale; "jpg_color" keeps colour; "pikepdf" is
    # structural-only (no re-render, colour preserved).
    methods: Tuple[str, ...] = ("jpg", "jpg_color", "png", "pikepdf")

    def __post_init__(self):
        """Fail fast (``ValueError``) on values that would silently produce broken output (a 0-point page box,
        an invalid codec setting, a ``methods`` string iterated per character). Valid configs are unchanged."""
        _check_dpi(self.dpi)
        for name, lo, hi in (("jpeg_quality", 1, 100), ("jpeg_quality_color", 1, 100), ("png_compress_level", -1, 9)):
            value = getattr(self, name)
            try:
                ok = not isinstance(value, bool) and lo <= operator.index(value) <= hi
            except TypeError:
                ok = False
            if not ok:
                raise ValueError(f"{name} muss eine ganze Zahl von {lo} bis {hi} sein, nicht {value!r}")
            object.__setattr__(self, name, operator.index(value))   # numpy ints -> int (Pillow rejects np.int64 quality)
        if self.colorspace not in ("gray", "rgb"):
            raise ValueError(f"colorspace muss 'gray' oder 'rgb' sein, nicht {self.colorspace!r}")
        for name in ("max_long_edge_pt", "max_width_pt"):
            value = getattr(self, name)
            if value is None:
                continue
            try:
                ok = isinstance(value, numbers.Real) and not isinstance(value, bool) and value > 0 and math.isfinite(value)
            except OverflowError:
                ok = False
            if not ok:
                raise ValueError(f"{name} muss None oder eine endliche Zahl > 0 sein, nicht {value!r}")
        if isinstance(self.methods, str) or not isinstance(self.methods, (tuple, list)):
            raise ValueError(f"methods muss ein Tupel von Methodennamen sein, nicht {self.methods!r}")
        for method in self.methods:
            if method not in ALL_METHODS:
                raise ValueError(f"Unbekannte Komprimierungsmethode: {method!r} (erlaubt: {', '.join(ALL_METHODS)})")
        object.__setattr__(self, "methods", tuple(self.methods))   # a list works, but keeps the frozen config hashable



# Module-level default used by all public entry points.
DEFAULT_CONFIG = CompressionConfig()


def compress_pdf_bytes(input_bytes: bytes, dpi: int = 150, method: str = "jpg") -> bytes:
    """Render-based compression followed by structural re-encode.

    Renders every page at the given DPI using ``method`` ("jpg" or "png"),
    then re-encodes the PDF structure with pypdf.  Returns the smaller of
    the compressed result and the original input so that callers always get
    at most the same size back.

    Valid method values: "jpg" (lossy JPEG, grayscale), "jpg_color" (colour JPEG), "png" (PNG, grayscale).
    An unknown method or ``dpi <= 0`` raises ``ValueError`` before anything is rendered; input that cannot be
    rasterized (empty, garbage, password protected, zero pages) is returned unchanged.
    """
    input_bytes = _check_input(input_bytes)
    if method not in RENDER_METHODS:
        raise ValueError(f"Unbekannte Komprimierungsmethode: {method!r} (erlaubt: {', '.join(RENDER_METHODS)})")
    _check_dpi(dpi)
    try:
        rendered = _render_pdf_as_images(input_bytes, dpi=dpi, method=method)
    except raster.RasterError as e:
        logger.warning("Kompression übersprungen (Quelle nicht renderbar): %s", e)
        return input_bytes
    reencoded = reencode_pdf_structure(rendered)
    # Guard against silent page loss: _render_pdf_as_images omits any page that fails to
    # render, so a smaller result could have *fewer* pages than the source (or pdfium may see more pages than
    # pikepdf counts). Never return a document whose page count differs, in either direction (same rule as
    # ``compress_all_methods``) — fall back to the original.
    try:
        n_in = _strict_page_count(input_bytes)
        n_out = _strict_page_count(reencoded)
        if n_in == 0 or n_out != n_in:
            return input_bytes
    except Exception:
        return input_bytes
    # Otherwise return whichever is smaller: the re-encoded result or the original.
    return reencoded if len(reencoded) < len(input_bytes) else input_bytes


def _strict_page_count(data: bytes) -> int:
    """Page count that RAISES on unreadable input (callers treat that as 'do not compress')."""
    with pikepdf.open(io.BytesIO(data), suppress_warnings=True) as pdf:
        return len(pdf.pages)


class CompressionCancelled(Exception):
    """Raised through the page loop when the node being compressed is removed
    (split/deleted/merged), so the (wasted) work stops instead of running on."""


class CompressionFailed(RuntimeError):
    """Compression could not run (source unreadable, or no candidate and a render method errored).

    Distinct from "nothing smaller": see ``compress_all_methods(strict=True)``.
    ``errors`` maps method name -> reason for every render method that failed."""

    def __init__(self, message: str, errors=None):
        super().__init__(message)
        self.errors = dict(errors or {})


class CandidateSet(dict):
    """The ``{method: bytes}`` result of :func:`compress_all_methods` (a plain ``dict`` in every respect:
    ``==``, ``json``, ``pickle``), plus ``.errors = {method: reason}`` for every render-based method that
    failed or lost pages. ``{}`` when everything worked, and also for an unreadable source (no method ran).
    A host should not persist a "nothing smaller" verdict derived from a set whose ``.errors`` is non-empty."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.errors = dict(args[0].errors) if args and isinstance(args[0], CandidateSet) else {}

    def copy(self):
        """A shallow copy that keeps (a copy of) ``.errors``; ``dict(r)``/``{**r}``/``r | {}`` return a plain dict."""
        return CandidateSet(self)


def compress_all_methods(
    input_bytes: bytes,
    dpi: Optional[float] = None,
    config: Optional[CompressionConfig] = DEFAULT_CONFIG,
    cancel=None,
    strict: bool = False,
) -> CandidateSet:
    """Run every available compression method and return {method_name: bytes}.

    Only entries smaller than the input are included. The dict is sorted
    smallest-first so callers can pick dict[next(iter(...))] for the best result.

    ``dpi`` defaults to ``config.dpi`` (150); an explicit ``dpi`` wins. An unknown name in ``config.methods`` or a non-positive /
    non-finite ``dpi`` is a programmer error: ``ValueError`` before anything
    is opened or rendered (never ``CompressionFailed``).

    The set of methods tried is taken from ``config.methods``; defaults are
    ("jpg", "jpg_color", "png", "pikepdf"). ``cancel`` is an optional predicate checked between
    methods and per page; if it returns True, ``CompressionCancelled`` is raised. Large documents are
    rendered on a thread pool, so ``cancel`` is called from worker threads and must be thread-safe.

    ``strict`` (default False = historic behaviour: failures log and yield ``{}``): with ``strict=True``
    any non-empty candidate set (``pikepdf`` included) is returned and never raises. ``CompressionFailed``
    (with ``.errors = {method: reason}``) is raised when the source is unreadable, or when there is NO
    candidate and at least one render-based method errored / was dropped for losing pages, so callers can
    tell "failed" from "nothing smaller" (no candidate, no error -> ``{}``). The structural ``pikepdf``
    method never counts as a failure (it falls back to the input on error).

    The result is a ``dict`` subclass (:class:`CandidateSet`): ``.errors`` carries the per-method reasons
    (the first per-page exception text included) even when other methods produced candidates.

    ``config=None`` means ``DEFAULT_CONFIG``.
    """
    if config is None:
        config = DEFAULT_CONFIG
    input_bytes = _check_input(input_bytes)
    dpi = config.dpi if dpi is None else dpi
    _check_dpi(dpi)
    for method in config.methods:
        if method not in ALL_METHODS:
            raise ValueError(f"Unbekannte Komprimierungsmethode: {method!r} (erlaubt: {', '.join(ALL_METHODS)})")
    candidates = CandidateSet()
    errors = candidates.errors
    # Source page count, for the truncation guard below. If even counting fails,
    # the input is too broken to compress safely — offer nothing.
    try:
        n_pages = _strict_page_count(input_bytes)
    except Exception as e:
        logger.warning("Kompression übersprungen (Quelle nicht lesbar): %s", e)
        if strict:
            raise CompressionFailed(f"Quelle nicht lesbar: {e}") from e
        return candidates
    if n_pages == 0:
        return candidates  # nothing to compress (a page-less document is never "smaller")

    for method in config.methods:
        if cancel is not None and cancel():
            raise CompressionCancelled()
        page_errors = []
        try:
            if method == "pikepdf":
                result = recompress_with_pikepdf(input_bytes)
            else:
                result = _render_pdf_as_images(input_bytes, dpi=dpi, method=method,
                                               config=config, cancel=cancel, page_errors=page_errors)
                result = reencode_pdf_structure(result)
            # Never offer a truncated candidate: _render_pdf_as_images SKIPS a page
            # that fails to rasterize, so a "smaller" result can be smaller because
            # pages are MISSING. Applying it would silently lose the page — and on
            # reload the stored pdf_length would shift every following node's pages.
            n_out = _strict_page_count(result)
            if n_out != n_pages:
                logger.warning("Kompression '%s' verworfen: %d statt %d Seiten",
                               method, n_out, n_pages)
                if method != "pikepdf":
                    errors[method] = f"{n_out} statt {n_pages} Seiten" + (
                        f" ({min(page_errors)[1]})" if page_errors else "")
                continue
            if len(result) < len(input_bytes):
                candidates[method] = result
        except CompressionCancelled:
            raise
        except Exception as e:
            logger.warning("Kompression '%s' fehlgeschlagen: %s", method, e)
            if method != "pikepdf":
                errors[method] = str(e) or type(e).__name__

    if strict and errors and not candidates:
        detail = "; ".join(f"{m}: {r}" for m, r in errors.items())
        raise CompressionFailed(f"Komprimierung fehlgeschlagen ({detail})", errors)
    ordered = CandidateSet(sorted(candidates.items(), key=lambda kv: len(kv[1])))
    ordered.errors = errors
    return ordered


# --- parallel page rendering ----------------------------------------------
# Compression rasterizes every page (the slow part). We spread that across a
# capped, below-normal-priority thread pool (terminal-server fair, see cpu.py).
# Each worker opens its own raster session over a contiguous page range and the image bytes are
# assembled back in page order → output is byte-identical to the sequential path. pdfium is not thread
# safe, so ``belegtool_compress.raster`` serialises every pdfium call under one process-wide lock
# (background priority: an interactive preview page overtakes this work). The pool therefore buys
# fairness (below-normal threads, the JPEG/PNG encoding overlaps the next render), not raw rasterizing
# throughput — which was GIL-limited (~1.2x) under PyMuPDF anyway.
# Only parallelize documents big enough to amortize the pool coordination; small and medium PDFs render
# inline (sequentially), which is plenty fast. One-line tunable.
_PARALLEL_MIN_PAGES = 50
_compress_pool = None
_compress_pool_lock = threading.Lock()


def _reset_pool_after_fork() -> None:
    """Child side of ``os.fork()`` only: the pool's threads do not exist in the child, so ``submit`` would never
    run anything and ``result()`` would block forever. Drop the inherited pool (never shut it down: its queue and
    locks belong to the parent) and its lock, a new pool is built on demand."""
    global _compress_pool, _compress_pool_lock
    _compress_pool = None
    _compress_pool_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_pool_after_fork)


def _get_compress_pool():
    global _compress_pool
    if _compress_pool is None:
        with _compress_pool_lock:
            if _compress_pool is None:
                from concurrent.futures import ThreadPoolExecutor
                _compress_pool = ThreadPoolExecutor(
                    max_workers=cpu.worker_count(),
                    initializer=cpu.set_current_thread_below_normal,
                    thread_name_prefix="compress-pool",
                )
    return _compress_pool


def _contiguous_chunks(n: int, k: int):
    """Split range(n) into <=k contiguous index lists (keeps page locality)."""
    size = (n + k - 1) // k
    return [list(range(i, min(i + size, n))) for i in range(0, n, size)]


# A render holds ~7 B/px at once (4 B pdfium bitmap + 3 B PIL image), per concurrent worker.
_BYTES_PER_PIXEL = 7


def _page_scale(page_w, page_h, dpi, config):
    """``(dpi_rel, target_w, target_h)`` for one page: the render DPI and the output page size in points.

    The ONE place that decides how a page is scaled (used by ``_page_pixels`` and ``_render_one_page``): a page
    whose displayed long edge exceeds ``config.max_long_edge_pt`` (or whose width exceeds the legacy
    ``config.max_width_pt``) is shrunk, aspect kept; every other page keeps its physical size and the stated
    DPI. The pixel budget (``capped_dpi_for_size``) is applied last."""
    scale = 1.0
    if config.max_long_edge_pt is not None and max(page_w, page_h) > config.max_long_edge_pt:
        scale = config.max_long_edge_pt / max(page_w, page_h)
    if config.max_width_pt is not None and page_w > config.max_width_pt:
        scale = min(scale, config.max_width_pt / page_w)
    dpi_rel = dpi if scale == 1.0 else max(1, int(dpi * scale))
    dpi_rel = capped_dpi_for_size(page_w, page_h, dpi_rel)
    return dpi_rel, page_w * scale, page_h * scale


def _page_pixels(page_w, page_h, dpi, config) -> float:
    """Pixels of one page as _render_one_page will render it (page scaling + pixel budget)."""
    dpi_rel, _w, _h = _page_scale(page_w, page_h, dpi, config)
    return (page_w * dpi_rel / 72.0) * (page_h * dpi_rel / 72.0)


def _ram_limited_workers(src, workers, n_pages, dpi, config) -> int:
    """Cap ``workers`` by the RAM available right now and the largest page's render size, so a stack of
    huge pages cannot make N concurrent renders exhaust the machine (unknown RAM -> unchanged)."""
    if cpu.available_ram() <= 0:
        return workers
    biggest = 0.0
    for i in range(n_pages):
        try:
            w, h = src.page_size(i)
        except Exception:
            continue
        biggest = max(biggest, _page_pixels(w, h, dpi, config))
    return cpu.workers_for_ram(workers, int(biggest * _BYTES_PER_PIXEL) + (1 << 20), cpu.available_ram())


def _render_one_page(doc, page_index, dpi, method, config, pil_mode):
    """Rasterize + encode a single page → (img_bytes, width, height). Pure: no shared state besides the
    rasterizer's own lock, so it is safe to run on a worker thread (with that thread's session ``doc``)."""
    page_w, page_h = doc.page_size(page_index)
    dpi_rel, target_width, target_height = _page_scale(page_w, page_h, dpi, config)
    image = doc.render(page_index, dpi_rel, gray=(pil_mode == "L"))
    buf = io.BytesIO()
    if method in ("jpg", "jpg_color"):
        quality = config.jpeg_quality_color if method == "jpg_color" else config.jpeg_quality
        image.save(buf, format="JPEG", quality=quality)
    elif method == "png":
        image.save(buf, format="PNG", compress_level=config.png_compress_level)
    else:
        raise ValueError(f"Unbekannte Komprimierungsmethode: {method}")
    return buf.getvalue(), target_width, target_height


def _render_chunk(input_bytes, indices, dpi, method, config, pil_mode, cancel=None, page_errors=None):
    """Render a contiguous range of pages on one worker, each chunk on its OWN raster session.
    Checks ``cancel`` per page so a removed node's compression stops promptly."""
    out = []
    with raster.open_pdf(input_bytes, background=True) as doc:
        for page_index in indices:
            if cancel is not None and cancel():
                raise CompressionCancelled()
            try:
                img, w, h = _render_one_page(doc, page_index, dpi, method, config, pil_mode)
                out.append((page_index, img, w, h))
            except CompressionCancelled:
                raise
            except Exception as e:
                logger.warning("Fehler bei Seite %d: %s", page_index + 1, e)
                if page_errors is not None:  # (page, text); the caller reports the lowest page
                    page_errors.append((page_index, str(e) or type(e).__name__))
    return out


def _render_pdf_as_images(
    input_bytes: bytes,
    dpi: int = DEFAULT_CONFIG.dpi,
    method: str = "jpg",
    config: CompressionConfig = DEFAULT_CONFIG,
    cancel=None,
    page_errors=None,
) -> bytes:
    """Renders every page to an image.  Broken pages are skipped.

    Greyscale for "jpg"/"png"; colour (RGB) for "jpg_color".

    Pages whose long edge exceeds config.max_long_edge_pt are scaled down to it (see ``_page_scale``).
    The colorspace, JPEG quality, and PNG compression level are taken from
    ``config`` so that all magic numbers are centralised in CompressionConfig.
    """
    # "jpg_color" always renders colour, regardless of the config colorspace;
    # the other image methods follow config.colorspace (grayscale by default).
    if method == "jpg_color":
        pil_mode = "RGB"
    else:
        pil_mode = "L" if config.colorspace == "gray" else "RGB"

    # rasterize+encode every page (the slow part) — across workers when it pays off
    with raster.open_pdf(input_bytes, background=True) as src:
        n_pages = src.page_count
        workers = min(cpu.worker_count(), max(1, n_pages))
        if workers > 1 and n_pages >= _PARALLEL_MIN_PAGES:
            workers = _ram_limited_workers(src, workers, n_pages, dpi, config)
    if workers <= 1 or n_pages < _PARALLEL_MIN_PAGES:
        rendered = _render_chunk(input_bytes, range(n_pages), dpi, method, config, pil_mode, cancel, page_errors)
    else:
        pool = _get_compress_pool()
        chunks = _contiguous_chunks(n_pages, workers)
        rendered = []
        stop = threading.Event()  # per call: tells running sibling chunks to stop at their next page
        cancel_all = (lambda: stop.is_set() or cancel()) if cancel is not None else stop.is_set
        futures = [pool.submit(_render_chunk, input_bytes, ch, dpi, method, config, pil_mode, cancel_all, page_errors)
                   for ch in chunks]
        try:
            for fut in futures:
                rendered.extend(fut.result())  # CompressionCancelled / chunk errors propagate here
        except BaseException:
            stop.set()
            for f in futures:
                f.cancel()  # stop siblings that haven't started instead of letting them run on
            concurrent.futures.wait(futures)  # running siblings exit at their next page boundary
            raise

    # assemble sequentially in page order → byte-identical to the old serial path
    rendered.sort(key=lambda t: t[0])
    return _assemble_pdf(rendered)


def _assemble_pdf(rendered) -> bytes:
    """One page per ``(index, image_bytes, width_pt, height_pt)``, the image fitted
    (aspect kept, centred) into the page. Built with pikepdf: JPEG data is embedded as is
    (DCTDecode); 8-bit non-interlaced grey/RGB PNG data is embedded as its deflated IDAT
    stream with a PNG predictor (no decode/re-encode); anything else is decoded by Pillow
    and stored deflated."""
    pdf = pikepdf.Pdf.new()
    shared = {}  # identical page images (repeated blank/stamp pages) are stored once, as fitz did
    for _idx, img_bytes, target_width, target_height in rendered:
        # SHA-1 is only a dedup key over our own encoder output (not an integrity/security check)
        key = hashlib.sha1(img_bytes).digest()
        if key not in shared:
            shared[key] = _image_xobject(pdf, img_bytes)
        xobj, px_w, px_h = shared[key]
        scale = min(target_width / px_w, target_height / px_h)
        dw, dh = px_w * scale, px_h * scale
        x, y = (target_width - dw) / 2.0, (target_height - dh) / 2.0
        content = "q %.6f 0 0 %.6f %.6f %.6f cm /Im0 Do Q" % (dw, dh, x, y)
        page = pikepdf.Dictionary(
            Type=pikepdf.Name.Page,
            MediaBox=pikepdf.Array([0, 0, float(target_width), float(target_height)]),
            Contents=pdf.make_stream(content.encode("ascii")),
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=xobj)),
        )
        pdf.pages.append(pikepdf.Page(page))
    out_buf = io.BytesIO()
    pdf.save(out_buf)
    return out_buf.getvalue()


def _png_idat(data: bytes):
    """``(width, height, colour_type, idat_bytes)`` of a PNG that can be embedded as is
    (8-bit grey/RGB, non-interlaced, no ancillary transparency), else ``None``."""
    import struct
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat, hdr = 8, [], None
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            hdr = struct.unpack(">IIBBBBB", body)
        elif ctype == b"IDAT":
            idat.append(body)
        elif ctype in (b"PLTE", b"tRNS"):
            return None
        elif ctype == b"IEND":
            break
    if hdr is None or not idat:
        return None
    w, h, depth, ctype_, _comp, _filt, interlace = hdr
    if depth != 8 or ctype_ not in (0, 2) or interlace != 0:
        return None
    return w, h, ctype_, b"".join(idat)


def _image_xobject(pdf, img_bytes: bytes):
    """PDF image XObject for encoded JPEG/PNG bytes -> ``(stream, px_width, px_height)``."""
    Name = pikepdf.Name
    with Image.open(io.BytesIO(img_bytes)) as im:
        fmt, mode, (px_w, px_h) = im.format, im.mode, im.size
        if fmt == "JPEG" and mode in ("L", "RGB"):
            stream = pikepdf.Stream(pdf, img_bytes)
            stream.Filter = Name.DCTDecode
            stream.ColorSpace = Name.DeviceGray if mode == "L" else Name.DeviceRGB
            stream.BitsPerComponent = 8
        else:
            png = _png_idat(img_bytes) if fmt == "PNG" else None
            if png is not None:
                _w, _h, ctype, idat = png
                colors = 1 if ctype == 0 else 3
                stream = pikepdf.Stream(pdf, idat)
                stream.Filter = Name.FlateDecode
                stream.DecodeParms = pikepdf.Dictionary(
                    Predictor=15, Colors=colors, BitsPerComponent=8, Columns=px_w)
                stream.ColorSpace = Name.DeviceGray if colors == 1 else Name.DeviceRGB
                stream.BitsPerComponent = 8
            else:
                # generic path: decode, flatten alpha onto white, store deflated raw samples
                import zlib
                if mode in ("LA", "RGBA", "P", "PA") or "transparency" in im.info:
                    rgba = im.convert("RGBA")
                    base = Image.new("RGB", rgba.size, (255, 255, 255))
                    base.paste(rgba, mask=rgba.getchannel("A"))
                    flat = base
                else:
                    flat = im.convert("L" if mode in ("L", "1", "I;16", "I", "F") else "RGB")
                stream = pikepdf.Stream(pdf, zlib.compress(flat.tobytes(), 6))
                stream.Filter = Name.FlateDecode
                stream.ColorSpace = Name.DeviceGray if flat.mode == "L" else Name.DeviceRGB
                stream.BitsPerComponent = 8
    stream.Type = Name.XObject
    stream.Subtype = Name.Image
    stream.Width = px_w
    stream.Height = px_h
    return stream, px_w, px_h


def reencode_pdf_structure(pdf_bytes: bytes) -> bytes:
    """Rewrites the PDF structure with pypdf (no image re-rendering); on failure the input is returned unchanged.

    Raises ``TypeError`` for non-bytes-like input."""
    pdf_bytes = _check_input(pdf_bytes)
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        buf = io.BytesIO()
        writer.write(buf)
        return buf.getvalue()
    except Exception as e:
        logger.warning("PDF-Reencode fehlgeschlagen: %s", e)
        return bytes(pdf_bytes)


def recompress_with_pikepdf(input_bytes: bytes) -> bytes:
    """Structurally recompresses a PDF using pikepdf (no image re-rendering); on failure the input is returned unchanged.

    Raises ``TypeError`` for non-bytes-like input."""
    input_bytes = _check_input(input_bytes)
    try:
        with pikepdf.open(io.BytesIO(input_bytes)) as pdf:
            output = io.BytesIO()
            pdf.save(output, compress_streams=True, recompress_flate=True)
            return output.getvalue()
    except Exception as e:
        logger.warning("pikepdf-Rekomprimierung fehlgeschlagen: %s", e)
        return bytes(input_bytes)
