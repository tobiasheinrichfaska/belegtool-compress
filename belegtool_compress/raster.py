# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""PDF rasterizer port + the pdfium backend (the ONLY place that rasterizes).

Replaces PyMuPDF/fitz (AGPL/Artifex) with ``pypdfium2`` (BSD-3-Clause / Apache-2.0, bundled pdfium).
Pure: no host imports. Callers (``belegtool_compress.compress``, the host's ``services.render``) only
see this small interface::

    with raster.open_pdf(raw) as doc:          # one parse, many pages
        doc.page_count                          # int
        doc.page_size(i)                        # (w, h) in points, as displayed (rotation/CropBox/UserUnit)
        doc.render(i, dpi, gray=False)          # PIL image, white background, annotations + form fields drawn

Measured parity with PyMuPDF and the decisions behind the details below: ``docs/pdfium-spike.md`` in the main (belegtool) repository.

* **Thread safety.** pdfium is NOT thread safe. Every pdfium call (open, size, render, close) runs under one
  process-wide ``PriorityLock``. Foreground requests (an interactive preview page) overtake queued background
  work (prefetch fill, compression), so an interactive page waits for at most ONE running render. A plain
  ``threading.Lock`` measured 5x the single-page latency under 4 background threads; the priority lock ~1.7x.
  Consequence: the background pools give fairness, not parallelism (they were GIL-bound under PyMuPDF too).
* **/UserUnit** is ignored by pdfium but honoured by MuPDF/Acrobat: the scale is multiplied by it here.
* **Greyscale** is rendered as RGB and converted with Pillow (``"L"``, ITU-R 601 luminance); pdfium's native
  grayscale flag matched PyMuPDF worse. (MuPDF's own ``csGRAY`` brightens saturated colours - pure red 129
  instead of luminance 76 - so colour stamps in the grey ``jpg``/``png`` variants come out slightly darker.)
* Backend selection: environment variable ``BELEG_RASTER`` (default ``pdfium``). Other backends (the
  PyMuPDF test oracle) register themselves via ``register_backend`` and are never imported by production code.
"""

import io
import logging
import os
import threading
from collections import OrderedDict
from typing import Callable, Dict, Optional, Tuple

from PIL import Image

from belegtool_compress import cpu

logger = logging.getLogger("belegtool_compress")

# Hard ceiling for ONE bitmap the backend itself will allocate (defence in depth; the callers clamp the DPI to
# ``pixels.MAX_RENDER_PIXELS`` = 64 MP first, so this only trips on a caller that forgot to).
MAX_BITMAP_PIXELS = 256_000_000


class RasterError(Exception):
    """The PDF could not be opened/rendered (damaged, password protected, absurd size)."""


# --------------------------------------------------------------------------- the process-wide lock

class PriorityLock:
    """Mutual exclusion with foreground priority: a background acquirer waits while any foreground
    acquirer is queued; otherwise first come, first served (by the OS condition variable)."""

    def __init__(self):
        self._cv = threading.Condition(threading.Lock())
        self._busy = False
        self._fg_waiting = 0
        # Per thread: a one-element list counting the foreground sessions that thread currently holds.
        self._tls = threading.local()

    def _held_cell(self) -> list:
        try:
            return self._tls.held
        except AttributeError:
            self._tls.held = [0]
            return self._tls.held

    def acquire(self, background: bool = False) -> None:
        with self._cv:
            if not background:
                self._fg_waiting += 1
            # A background acquirer yields to foreground sessions of OTHER threads only: its own open
            # foreground session (e.g. compress_pdf_bytes inside ``with open_pdf``) cannot finish while it waits.
            # The thread's own count is re-read on every check, so a decrement during the wait is honoured.
            try:
                while self._busy or (background and self._fg_waiting - self._held_cell()[0] > 0):
                    self._cv.wait()
            finally:
                if not background:
                    self._fg_waiting -= 1
            self._busy = True

    def release(self) -> None:
        with self._cv:
            self._busy = False
            self._cv.notify_all()

    def try_acquire(self) -> bool:
        """Non-blocking acquire (for ``__del__``, which may run on a thread that already holds the lock)."""
        if not self._cv.acquire(blocking=False):
            return False
        try:
            if self._busy:
                return False
            self._busy = True
            return True
        finally:
            self._cv.release()

    def foreground_enter(self):
        """Register a foreground *session*: background work waits until every such session has left, so an
        interactive page (open + size + render = several acquisitions) is not interleaved with background renders.
        Returns the counter cell of the calling thread; pass it to ``foreground_leave``, which may run elsewhere
        (garbage collection on another thread)."""
        with self._cv:
            self._fg_waiting += 1
            cell = self._held_cell()
            cell[0] += 1
            return cell

    def foreground_leave(self, cell: list = None) -> None:
        with self._cv:
            self._fg_waiting -= 1
            if cell is not None:
                cell[0] -= 1
            self._cv.notify_all()


PDFIUM_LOCK = PriorityLock()


def current_thread_holds_foreground() -> bool:
    """True if the calling thread currently holds an open foreground raster session. Work handed to other
    threads would not inherit that ownership and could wait forever on foreground priority."""
    return PDFIUM_LOCK._held_cell()[0] > 0

# Documents whose session was garbage-collected while PDFIUM_LOCK was busy. They are parked here (not freed
# unlocked by pypdfium2's finalizer) and closed under PDFIUM_LOCK by the next session acquire/close/__del__.
_DEFERRED_LOCK = threading.Lock()
_DEFERRED_DOCS: list = []

# (units, page count) pairs whose /UserUnit length mismatch has already been logged.
_UNITS_WARN_LOCK = threading.Lock()
_UNITS_WARNED: "OrderedDict[tuple, None]" = OrderedDict()  # bounded, oldest evicted first
_UNITS_WARNED_MAX = 64


def _park_document(pdf) -> None:
    with _DEFERRED_LOCK:
        _DEFERRED_DOCS.append(pdf)


def _drain_deferred() -> None:
    """Close parked documents. The caller must hold PDFIUM_LOCK. Never raises."""
    with _DEFERRED_LOCK:
        docs = list(_DEFERRED_DOCS)
        _DEFERRED_DOCS.clear()
    for pdf in docs:
        try:
            pdf.close()
        except Exception:  # pragma: no cover
            pass


# --------------------------------------------------------------------------- /UserUnit (per document, once)

def _user_units(raw: bytes) -> Tuple[float, ...]:
    """Per-page /UserUnit (1.0 when absent; ``()`` when all pages are 1.0). Costs a pikepdf parse only for
    documents that contain the literal ``UserUnit`` or object streams (where a page dict may hide).
    No global cache: callers that open ``raw`` several times compute this once and pass it to ``open_pdf``."""
    units: Tuple[float, ...] = ()
    if b"UserUnit" in raw or b"ObjStm" in raw:
        try:
            import pikepdf
            with pikepdf.open(io.BytesIO(raw), suppress_warnings=True) as pdf:
                units = tuple(_unit_of(p.obj) for p in pdf.pages)
        except Exception:
            units = ()
    if all(u == 1.0 for u in units):
        units = ()
    return units


def user_units(raw: bytes) -> Tuple[float, ...]:
    """Public helper: the value to pass as ``open_pdf(raw, user_units=...)`` (one parse per call)."""
    return _user_units(raw) if raw else ()


def _unit_of(page_obj) -> float:
    try:
        u = float(page_obj.get("/UserUnit", 1.0))
    except Exception:
        return 1.0
    return u if u > 0 else 1.0


# --------------------------------------------------------------------------- pdfium backend

def _pdfium():
    try:
        import pypdfium2
    except ImportError as e:  # pragma: no cover
        raise RasterError("pypdfium2 ist nicht installiert") from e
    return pypdfium2


class _PdfiumSession:
    def __init__(self, raw: bytes, background: Optional[bool], user_units: Optional[Tuple[float, ...]] = None):
        self._bg = cpu.is_background_thread() if background is None else bool(background)
        self._units = (_user_units(raw) if raw else ()) if user_units is None else tuple(user_units)
        self._pdf = None
        self._fg = not self._bg
        self._fg_cell = None
        if self._fg:  # held until close(): keeps background work out between this session's own calls
            self._fg_cell = PDFIUM_LOCK.foreground_enter()
        try:
            self._open(raw)
        except BaseException:
            self._leave_foreground()
            raise
        self._warn_units_mismatch()

    def _warn_units_mismatch(self) -> None:
        """Per-page units that do not match the page count are unusable for those pages: they are treated as
        1.0 (``_unit``), and the mismatch is logged once per (units, count) pair, not once per worker session."""
        if not self._units or len(self._units) == self._count:
            return
        key = (len(self._units), self._count, tuple(self._units))
        with _UNITS_WARN_LOCK:
            if key in _UNITS_WARNED:
                return
            _UNITS_WARNED[key] = None
            while len(_UNITS_WARNED) > _UNITS_WARNED_MAX:
                _UNITS_WARNED.popitem(last=False)
        logger.warning("/UserUnit-Liste hat %d Einträge, das Dokument %d Seiten; fehlende Seiten nutzen 1.0",
                       len(self._units), self._count)

    def _open(self, raw: bytes) -> None:
        pdfium = _pdfium()
        PDFIUM_LOCK.acquire(self._bg)
        try:
            _drain_deferred()
            try:
                self._pdf = pdfium.PdfDocument(raw)
                try:  # form fields only draw when the form environment exists; documents without forms: no-op
                    self._pdf.init_forms()
                except Exception:
                    pass
                self._count = len(self._pdf)
            except Exception as e:
                self._close_locked()
                raise RasterError(f"PDF konnte nicht geöffnet werden: {e}") from e
        finally:
            PDFIUM_LOCK.release()

    # -- helpers
    def _unit(self, index: int) -> float:
        return self._units[index] if index < len(self._units) else 1.0

    def _check(self, index: int) -> None:
        if self._pdf is None:
            raise RasterError("Dokument ist geschlossen")
        if not 0 <= index < self._count:
            raise IndexError(f"Seite {index} außerhalb 0..{self._count - 1}")

    def _leave_foreground(self) -> None:
        if self._fg:
            self._fg = False
            PDFIUM_LOCK.foreground_leave(self._fg_cell)

    def _close_locked(self) -> None:
        pdf, self._pdf = self._pdf, None
        if pdf is not None:
            try:
                pdf.close()
            except Exception:  # pragma: no cover
                pass

    # -- port
    @property
    def page_count(self) -> int:
        return self._count if self._pdf is not None else 0

    def page_size(self, index: int) -> Tuple[float, float]:
        self._check(index)
        PDFIUM_LOCK.acquire(self._bg)
        try:
            _drain_deferred()
            page = self._pdf[index]
            try:
                w, h = page.get_size()
            finally:
                page.close()
        except Exception as e:
            raise RasterError(f"Seitengröße nicht lesbar: {e}") from e
        finally:
            PDFIUM_LOCK.release()
        u = self._unit(index)
        return (w * u, h * u)

    def render(self, index: int, dpi: float, gray: bool = False) -> Image.Image:
        self._check(index)
        scale = dpi * self._unit(index) / 72.0
        out = None
        PDFIUM_LOCK.acquire(self._bg)
        try:
            _drain_deferred()
            page = self._pdf[index]
            try:
                w, h = page.get_size()
                if (w * scale) * (h * scale) > MAX_BITMAP_PIXELS:
                    raise RasterError(f"Seite {index} bei {dpi:g} DPI zu groß "
                                      f"({w * scale:.0f}x{h * scale:.0f} px)")
                bitmap = page.render(scale=scale, rotation=0, grayscale=False,
                                     fill_color=(255, 255, 255, 255),
                                     may_draw_forms=True, draw_annots=True)
                try:
                    # to_pil() shares the native bitmap buffer: convert (which copies) before closing it
                    out = bitmap.to_pil().convert("L" if gray else "RGB")
                finally:
                    bitmap.close()
            finally:
                page.close()
        except RasterError:
            raise
        except Exception as e:
            raise RasterError(f"Seite {index} nicht renderbar: {e}") from e
        finally:
            PDFIUM_LOCK.release()
        return out

    def close(self) -> None:
        try:
            if self._pdf is not None:
                PDFIUM_LOCK.acquire(self._bg)
                try:
                    self._close_locked()
                    _drain_deferred()
                finally:
                    PDFIUM_LOCK.release()
        finally:
            self._leave_foreground()

    def __del__(self):  # a leaked foreground session must never starve background work for good
        try:  # close the document under the lock, or park it: pypdfium2's finalizer must never free it unlocked
            if self._pdf is not None:
                if PDFIUM_LOCK.try_acquire():
                    try:
                        self._close_locked()
                        _drain_deferred()
                    finally:
                        PDFIUM_LOCK.release()
                else:
                    pdf, self._pdf = self._pdf, None
                    _park_document(pdf)
        except Exception:
            pass
        try:
            self._leave_foreground()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class PdfiumBackend:
    """Production backend: pypdfium2 (BSD-3/Apache-2.0) under the process-wide ``PDFIUM_LOCK``."""
    name = "pdfium"

    def open(self, raw: bytes, background: Optional[bool] = None,
             user_units: Optional[Tuple[float, ...]] = None) -> _PdfiumSession:
        return _PdfiumSession(raw, background, user_units)


# --------------------------------------------------------------------------- selection

_FACTORIES: Dict[str, Callable[[], object]] = {"pdfium": PdfiumBackend}


def register_backend(name: str, factory: Callable[[], object]) -> None:
    """Make ``BELEG_RASTER=<name>`` selectable (used by the PyMuPDF test oracle; not by production)."""
    _FACTORIES[name.strip().lower()] = factory


def get_backend(name: Optional[str] = None):
    """The backend named by ``name`` / ``BELEG_RASTER`` (default ``pdfium``; unknown names fall back)."""
    wanted = (name or os.environ.get("BELEG_RASTER", "") or "pdfium").strip().lower()
    factory = _FACTORIES.get(wanted)
    if factory is None:
        logger.warning("Unbekanntes Raster-Backend %r - verwende pdfium.", wanted)
        factory = _FACTORIES["pdfium"]
    return factory()


def open_pdf(raw: bytes, background: Optional[bool] = None,
             user_units: Optional[Tuple[float, ...]] = None):
    """Open ``raw`` with the selected backend. Raises ``RasterError`` for unusable input.

    ``user_units`` is a precomputed ``user_units(raw)`` result; ``None`` parses it for this session."""
    if not raw:
        raise RasterError("leeres PDF")
    backend = get_backend()
    if user_units is None:
        return backend.open(raw, background)
    return backend.open(raw, background, user_units)
