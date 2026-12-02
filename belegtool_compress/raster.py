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

Measured parity with PyMuPDF and the decisions behind the details below: the pdfium spike notes (not part of this
repository).

* **Thread safety.** pdfium is NOT thread safe. Every pdfium call (open, size, render, close) runs under one
  process-wide plain ``threading.Lock`` (``_LOCK``). Foreground calls (an interactive preview page) are counted
  while they run or wait (``_fg``, registered per CALL, never per session); background calls poll until the count is
  zero, for at most ``_BG_WAIT_CAP`` (0.5 s) per call, then queue like everybody else. An interactive page therefore
  waits for at most one running render, and an orphaned count (an asynchronous exception between ``+= 1`` and its
  ``finally``) delays background work by the cap instead of starving it. Consequence: the background pools give
  fairness, not parallelism (they were GIL-bound under PyMuPDF too).
* **Close your sessions, but nothing breaks if you do not.** ``with raster.open_pdf(raw) as doc:`` (or
  ``doc.close()``) closes the document under the lock. ``close()`` and ``__del__`` NEVER block - the garbage
  collector can run them on a thread that already holds the (non-reentrant) lock, e.g. while finalizing an abandoned
  generator: if the lock is busy the pdfium document is parked and the next rasterizer call closes it under the lock.
  A parked document stays open until then (memory only). Limit: a leaked session that is part of a reference CYCLE
  is collected with pypdfium2's own weakref finalizer running first, which closes the document on the collecting
  thread, not under the lock (a data race inside pdfium if another thread is rendering at that moment; a caller
  contract violation, not defended - the finalizer cannot be re-routed without pypdfium2's private API).
* **/UserUnit** is ignored by pdfium but honoured by MuPDF/Acrobat: the scale is multiplied by it here.
* **Greyscale** is rendered as RGB and converted with Pillow (``"L"``, ITU-R 601 luminance); pdfium's native
  grayscale flag matched PyMuPDF worse. (MuPDF's own ``csGRAY`` brightens saturated colours - pure red 129
  instead of luminance 76 - so colour stamps in the grey ``jpg``/``png`` variants come out slightly darker.)
* Backend selection: environment variable ``BELEG_RASTER`` (default ``pdfium``). Other backends (the
  PyMuPDF test oracle) register themselves via ``register_backend`` and are never imported by production code.
"""

import contextlib
import io
import logging
import os
import re
import threading
import time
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

_BG_WAIT_CAP = 0.5  # s: the longest ONE background call waits for foreground calls to finish, then it just queues
_BG_POLL_S = 0.003

_LOCK = threading.Lock()  # serialises every pdfium call (open, size, render, close)
_fg_mu = threading.Lock()  # guards only the tiny increments of ``_fg``; never held across pdfium work
_fg = 0  # foreground calls running or waiting for ``_LOCK`` (registered per call, never per session)
_DEFERRED: list = []  # pdfium documents whose close found the lock busy; the next call closes them under it


def _unregister_fg() -> None:
    global _fg
    with _fg_mu:
        if _fg > 0:  # never below zero: a negative count would hide the next registration
            _fg -= 1


def _drain_deferred() -> None:
    """Close the parked documents (``_LOCK`` must be held)."""
    while _DEFERRED:
        try:
            pdf = _DEFERRED.pop()
        except IndexError:
            break
        try:
            pdf.close()
        except Exception:  # pragma: no cover
            pass


def _acquire_background() -> None:
    """Wait (polling, at most ``_BG_WAIT_CAP``) until no foreground call is running or waiting, then take ``_LOCK``.
    The cap bounds the damage of a foreground registration that is never removed (an asynchronous exception between
    ``+= 1`` and its ``finally``): background work is delayed by at most the cap per call, never starved."""
    deadline = time.monotonic() + _BG_WAIT_CAP
    while True:
        while _fg > 0 and time.monotonic() < deadline:
            time.sleep(_BG_POLL_S)
        _LOCK.acquire()
        if _fg == 0 or time.monotonic() >= deadline:
            return
        _LOCK.release()  # a foreground call registered meanwhile: let it go first


@contextlib.contextmanager
def _pdfium_call(background: bool):
    """Every pdfium call runs inside this: ``_LOCK`` held, foreground calls counted (and preferred) while they run
    or wait."""
    global _fg
    if background:
        _acquire_background()
    else:
        with _fg_mu:
            _fg += 1
        try:
            _LOCK.acquire()
        except BaseException:
            _unregister_fg()
            raise
    try:
        _drain_deferred()
        yield
    finally:
        _LOCK.release()
        if not background:
            _unregister_fg()


def _close_or_park(pdf) -> None:
    """Close a pdfium document WITHOUT ever blocking: ``close()`` and ``__del__`` may run on a thread that already
    holds ``_LOCK`` (the garbage collector can fire at any bytecode, e.g. finalizing an abandoned generator whose
    ``with`` holds a session), and ``_LOCK`` is not reentrant. When the lock is busy the document is parked."""
    if _LOCK.acquire(blocking=False):
        try:
            pdf.close()
            _drain_deferred()
        except Exception:  # pragma: no cover
            pass
        finally:
            _LOCK.release()
    else:
        _DEFERRED.append(pdf)


def _after_fork_in_child() -> None:
    """``os.fork()`` / ``multiprocessing`` "fork": locks held by threads that do not exist in the child would block
    it forever. Runs in the child only (never touches the parent's state)."""
    global _LOCK, _fg_mu, _fg, _UU_LOCK
    try:
        _LOCK = threading.Lock()
        _fg_mu = threading.Lock()
        _fg = 0
        _DEFERRED.clear()
        _UU_LOCK = threading.Lock()
    except Exception:  # pragma: no cover - a fork handler must never raise
        pass


if hasattr(os, "register_at_fork"):  # not on every platform (e.g. Windows)
    os.register_at_fork(after_in_child=_after_fork_in_child)


# --------------------------------------------------------------------------- /UserUnit (per document, once)

_UU_LOCK = threading.Lock()
_UU_CACHE: list = []  # [(raw, units)] newest last; holds a strong ref so ``is`` identity can't be recycled
_UU_MAX = 4
# A name may spell any character as #XX (``/User#55nit`` is ``/UserUnit``, ``/Obj#53tm`` is ``/ObjStm``), so the
# literal-bytes pre-filter below also lets through a name whose FIRST escape sits within its first 8 characters
# (both names are 8 and 6 letters long, so the part before their first escape is plain letters). Linear scan:
# ~12 ms per 20 MB of random/compressed data, <0.3 s for 20 MB of adversarial slash-dense text (once per bytes).
_ESCAPED_NAME = re.compile(rb"/[A-Za-z]{0,7}#[0-9A-Fa-f]{2}")


def _user_units(raw: bytes) -> Tuple[float, ...]:
    """Per-page /UserUnit (1.0 when absent). Costs a pikepdf parse only for documents that contain the
    literal ``UserUnit``, object streams (where a page dict may hide) or an escaped name that could spell either;
    looked up once per bytes object."""
    with _UU_LOCK:
        for cached_raw, units in _UU_CACHE:
            if cached_raw is raw:
                return units
    units: Tuple[float, ...] = ()
    if b"UserUnit" in raw or b"ObjStm" in raw or _ESCAPED_NAME.search(raw):
        try:
            import pikepdf
            with pikepdf.open(io.BytesIO(raw), suppress_warnings=True) as pdf:
                units = tuple(_unit_of(p.obj) for p in pdf.pages)
        except Exception:
            units = ()
    if all(u == 1.0 for u in units):
        units = ()
    with _UU_LOCK:
        _UU_CACHE.append((raw, units))
        del _UU_CACHE[:-_UU_MAX]
    return units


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
    def __init__(self, raw: bytes, background: Optional[bool]):
        self._bg = cpu.is_background_thread() if background is None else bool(background)
        self._units = _user_units(raw) if raw else ()
        self._pdf = None
        self._open(raw)

    def _open(self, raw: bytes) -> None:
        pdfium = _pdfium()
        with _pdfium_call(self._bg):
            try:
                self._pdf = pdfium.PdfDocument(raw)
                try:  # form fields only draw when the form environment exists; documents without forms: no-op
                    self._pdf.init_forms()
                except Exception:
                    pass
                self._count = len(self._pdf)
                if self._units and len(self._units) != self._count:
                    self._units = ()  # pikepdf and pdfium disagree on the page list (hostile page tree): never put a unit on the wrong page
            except Exception as e:
                self._close_locked()
                raise RasterError(f"PDF konnte nicht geöffnet werden: {e}") from e

    # -- helpers
    def _unit(self, index: int) -> float:
        return self._units[index] if index < len(self._units) else 1.0

    def _check(self, index: int) -> None:
        if self._pdf is None:
            raise RasterError("Dokument ist geschlossen")
        if not 0 <= index < self._count:
            raise IndexError(f"Seite {index} außerhalb 0..{self._count - 1}")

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
        try:
            with _pdfium_call(self._bg):
                page = self._pdf[index]
                try:
                    w, h = page.get_size()
                finally:
                    page.close()
        except Exception as e:
            raise RasterError(f"Seitengröße nicht lesbar: {e}") from e
        u = self._unit(index)
        return (w * u, h * u)

    def render(self, index: int, dpi: float, gray: bool = False) -> Image.Image:
        self._check(index)
        scale = dpi * self._unit(index) / 72.0
        try:
            with _pdfium_call(self._bg):
                page = self._pdf[index]
                try:
                    w, h = page.get_size()
                    if (w * scale) * (h * scale) > MAX_BITMAP_PIXELS:
                        raise RasterError(f"Seite {index + 1} bei {dpi:g} DPI zu groß "
                                          f"({w * scale:.0f}x{h * scale:.0f} px)")
                    bitmap = page.render(scale=scale, rotation=0, grayscale=False,
                                         fill_color=(255, 255, 255, 255),
                                         may_draw_forms=True, draw_annots=True)
                    try:
                        img = bitmap.to_pil()
                        img.load()
                        # to_pil() already yields an owned RGB image for our (white-filled) render; converting
                        # RGB->RGB would only allocate a second full-frame copy (~3 B/px, per concurrent worker).
                        if gray or img.mode != "RGB":
                            img = img.convert("L" if gray else "RGB")
                    finally:
                        bitmap.close()  # FPDFBitmap_Destroy under the lock, not whenever the GC gets to it
                finally:
                    page.close()
        except RasterError:
            raise
        except Exception as e:
            raise RasterError(f"Seite {index + 1} nicht renderbar: {e}") from e
        return img

    def close(self) -> None:
        pdf, self._pdf = self._pdf, None
        if pdf is not None:
            _close_or_park(pdf)

    def __del__(self):  # never blocks: may run inside the lock's own critical section
        try:
            self.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class PdfiumBackend:
    """Production backend: pypdfium2 (BSD-3/Apache-2.0) under the process-wide ``_LOCK``."""
    name = "pdfium"

    def open(self, raw: bytes, background: Optional[bool] = None) -> _PdfiumSession:
        return _PdfiumSession(raw, background)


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
        cpu._warn_once("raster:" + wanted, "Unbekanntes Raster-Backend %r - verwende pdfium.", wanted)
        factory = _FACTORIES["pdfium"]
    return factory()


def open_pdf(raw: bytes, background: Optional[bool] = None):
    """Open ``raw`` with the selected backend. Raises ``RasterError`` for unusable input."""
    if not raw:
        raise RasterError("leeres PDF")
    if not isinstance(raw, bytes):  # bytearray / memoryview: the backends (and the UserUnit cache) need bytes
        raw = bytes(raw)
    return get_backend().open(raw, background)
