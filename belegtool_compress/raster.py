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

Measured parity with PyMuPDF and the decisions behind the details below: ``docs/pdfium-spike.md``.

* **Thread safety.** pdfium is NOT thread safe. Every pdfium call (open, size, render, close) runs under one
  process-wide ``PriorityLock``. Foreground requests (an interactive preview page) overtake queued background
  work (prefetch fill, compression), so an interactive page waits for at most ONE running render. A plain
  ``threading.Lock`` measured 5x the single-page latency under 4 background threads; the priority lock ~1.7x.
  Consequence: the background pools give fairness, not parallelism (they were GIL-bound under PyMuPDF too).
* **Close your sessions (caller contract).** ``with raster.open_pdf(raw) as doc:`` (or ``doc.close()``) closes the
  document under the lock. A session that is leaked instead is cleaned up by the garbage collector: its foreground
  registration is released lock-free (so background work is never starved), but pypdfium2's own finalizer then
  calls ``FPDF_CloseDocument`` on whatever thread runs the collection, NOT under ``PDFIUM_LOCK``; if another thread
  is mid-render at that moment this is a data race inside pdfium. Accepted (a contract violation by the caller;
  the finalizer chain of pypdfium2 cannot be re-routed through the lock without relying on its private API).
* **/UserUnit** is ignored by pdfium but honoured by MuPDF/Acrobat: the scale is multiplied by it here.
* **Greyscale** is rendered as RGB and converted with Pillow (``"L"``, ITU-R 601 luminance); pdfium's native
  grayscale flag matched PyMuPDF worse. (MuPDF's own ``csGRAY`` brightens saturated colours - pure red 129
  instead of luminance 76 - so colour stamps in the grey ``jpg``/``png`` variants come out slightly darker.)
* Backend selection: environment variable ``BELEG_RASTER`` (default ``pdfium``). Other backends (the
  PyMuPDF test oracle) register themselves via ``register_backend`` and are never imported by production code.
"""

import collections
import io
import logging
import os
import re
import threading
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

_WAIT_SAFETY_S = 0.25  # upper bound of one condition wait: safety net for a leave queued while ``_cv`` was held


class PriorityLock:
    """Mutual exclusion with foreground priority: a background acquirer waits while any foreground
    acquirer is queued; otherwise first come, first served (by the OS condition variable).

    A *leaked* foreground session is finalized by the garbage collector, which can run at any bytecode boundary -
    also on a thread that is inside this lock's critical section (a non-reentrant lock would deadlock on itself).
    The finalizer therefore never blocks: :meth:`foreground_leave_nowait` queues the leave and applies it at once if
    the lock is free; otherwise the holder applies it before it leaves its critical section.

    Wake-up invariant (every change of ``_fg_waiting`` / ``_pending`` / ``_busy`` must be followed by a notify or be
    picked up by a waiter): (1) every writer of ``_fg_waiting``/``_busy`` holds ``_cv`` and notifies; (2) a queued leave
    is applied by *whoever next holds ``_cv``* - acquire/release/enter/leave drain on entry/exit, the wait loop of
    :meth:`acquire` drains before EVERY wait (a finalizer on the waiter's own thread, or one racing on another
    thread, can queue a leave while ``_cv`` is held and the try-acquire fails); (3) the one window no drain can
    close - a leave queued after the waiter's last ``_pending`` check but before ``wait()`` releases ``_cv`` -
    is covered by bounding the wait (``_WAIT_SAFETY_S``), so a waiter re-checks the queue at the latest then.

    ``_fg_waiting`` never goes below zero (a negative count is truthy and would block background work for good).

    **Accepted limits (documented, not defended):** (a) an *asynchronous* exception (``KeyboardInterrupt`` delivered
    to the main thread, ``MemoryError``) that lands inside one of the few-bytecode windows of :meth:`acquire` /
    :meth:`release` / :meth:`_flush` - e.g. between ``_fg_waiting += 1`` and the ``try`` that undoes it, or after
    ``_busy = True`` before the call returns - can leak that bit of state (a stale foreground registration, or a lock
    that stays busy). Python offers no way to make such windows atomic; an interrupt DURING ``wait()`` is handled.
    (b) On Windows a background holder runs at below-normal thread priority; a holder preempted by unrelated
    normal-priority work can keep a foreground waiter waiting for longer than one render (priority inversion; the
    "at most one running render" statement assumes the holder gets CPU time)."""

    def __init__(self):
        self._cv = threading.Condition(threading.Lock())
        self._busy = False
        self._fg_waiting = 0
        self._epoch = 0  # bumped by ``_reset_after_fork``; a foreground registration of an older epoch is void
        self._pending: "collections.deque[int]" = collections.deque()  # epochs of finalized sessions, not yet applied

    def _unregister_locked(self) -> None:
        """``_fg_waiting -= 1``, but never below zero (``_cv`` must be held): a negative count is truthy, so one
        unmatched leave (a bug, or an exception delivered between a registration and its bookkeeping) would block
        every background acquirer for good."""
        if self._fg_waiting > 0:
            self._fg_waiting -= 1

    def _drain_locked(self) -> None:
        """Apply the queued leaves (``_cv`` must be held)."""
        drained = False
        while True:
            try:
                epoch = self._pending.popleft()
            except IndexError:
                break
            drained = True
            if epoch == self._epoch:
                self._unregister_locked()
        if drained:
            self._cv.notify_all()

    def _flush(self) -> None:
        """Called AFTER leaving a critical section: a finalizer that found the lock busy queued its leave after the
        holder's last drain; pick it up here (blocking is fine: no lock is held by this call)."""
        while self._pending:
            with self._cv:
                self._drain_locked()

    def acquire(self, background: bool = False) -> None:
        with self._cv:
            if not background:
                self._fg_waiting += 1
            try:
                while self._busy or (background and self._fg_waiting > 0):
                    if self._pending:  # a finalizer queued a leave while we held ``_cv``: apply it, then re-check
                        self._drain_locked()
                        continue
                    self._cv.wait(_WAIT_SAFETY_S)
            finally:
                if not background:
                    self._unregister_locked()
            self._busy = True
            self._drain_locked()
        self._flush()

    def release(self) -> None:
        with self._cv:
            self._busy = False
            self._drain_locked()
            self._cv.notify_all()
        self._flush()

    def foreground_enter(self) -> int:
        """Register a foreground *session*: background work waits until every such session has left, so an
        interactive page (open + size + render = several acquisitions) is not interleaved with background renders.
        Returns the epoch to hand back to :meth:`foreground_leave`."""
        with self._cv:
            self._fg_waiting += 1
            epoch = self._epoch
            self._drain_locked()
        self._flush()
        return epoch

    def foreground_leave(self, epoch: Optional[int] = None) -> None:
        """Unregister a foreground session. A registration made before a ``fork()`` (older ``epoch``) is void in the
        child, whose counters were reset, so it must not be subtracted again."""
        with self._cv:
            if epoch is None or epoch == self._epoch:
                self._unregister_locked()
            self._drain_locked()
            self._cv.notify_all()
        self._flush()

    def foreground_leave_nowait(self, epoch: int) -> None:
        """Lock-free variant for finalizers (never blocks, safe to run inside this lock's own critical section)."""
        self._pending.append(epoch)  # deque.append is atomic
        if self._cv.acquire(blocking=False):
            try:
                self._drain_locked()
            finally:
                self._cv.release()

    def _reset_after_fork(self) -> None:
        """Child side of ``os.fork()`` ONLY: the thread that held the lock / the foreground sessions of the parent do
        not exist here, so start from a fresh, free lock (the old condition lock may be held forever)."""
        self._cv = threading.Condition(threading.Lock())
        self._busy = False
        self._fg_waiting = 0
        self._pending = collections.deque()
        self._epoch += 1


PDFIUM_LOCK = PriorityLock()


def _after_fork_in_child() -> None:
    """``os.fork()`` / ``multiprocessing`` "fork": locks held by threads that do not exist in the child would block
    it forever. Runs in the child only (never touches the parent's state)."""
    global _UU_LOCK
    try:
        PDFIUM_LOCK._reset_after_fork()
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
        self._raw = raw
        self._units = _user_units(raw) if raw else ()
        self._pdf = None
        self._fg = False  # "registered" flag: set only once ``foreground_enter`` has RETURNED, so a session whose
        self._fg_epoch = 0  # registration never got counted cannot unregister (from ``__del__``) one it never made
        if not self._bg:  # held until close(): keeps background work out between this session's own calls
            self._fg_epoch = PDFIUM_LOCK.foreground_enter()
            self._fg = True
        try:
            self._open(raw)
        except BaseException:
            self._leave_foreground()
            raise

    def _open(self, raw: bytes) -> None:
        pdfium = _pdfium()
        PDFIUM_LOCK.acquire(self._bg)
        try:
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

    def _leave_foreground(self, nowait: bool = False) -> None:
        if self._fg:
            self._fg = False
            if nowait:
                PDFIUM_LOCK.foreground_leave_nowait(self._fg_epoch)
            else:
                PDFIUM_LOCK.foreground_leave(self._fg_epoch)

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
        PDFIUM_LOCK.acquire(self._bg)
        try:
            page = self._pdf[index]
            try:
                w, h = page.get_size()
                if (w * scale) * (h * scale) > MAX_BITMAP_PIXELS:
                    raise RasterError(f"Seite {index + 1} bei {dpi:g} DPI zu groß "
                                      f"({w * scale:.0f}x{h * scale:.0f} px)")
                bitmap = page.render(scale=scale, rotation=0, grayscale=False,
                                     fill_color=(255, 255, 255, 255),
                                     may_draw_forms=True, draw_annots=True)
                img = bitmap.to_pil()
                img.load()
            finally:
                page.close()
        except RasterError:
            raise
        except Exception as e:
            raise RasterError(f"Seite {index + 1} nicht renderbar: {e}") from e
        finally:
            PDFIUM_LOCK.release()
        # to_pil() already yields an owned RGB image for our (white-filled) render; converting RGB->RGB
        # would only allocate a second full-frame copy (~3 B/px, per concurrent worker).
        if not gray and img.mode == "RGB":
            return img
        return img.convert("L" if gray else "RGB")

    def close(self) -> None:
        try:
            if self._pdf is not None:
                PDFIUM_LOCK.acquire(self._bg)
                try:
                    self._close_locked()
                finally:
                    PDFIUM_LOCK.release()
        finally:
            self._leave_foreground()

    def __del__(self):  # a leaked foreground session must never starve background work for good
        try:
            self._leave_foreground(nowait=True)  # the GC may run inside the lock's own critical section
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
