# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""CPU fairness primitives for the background render/compression workers.

The point of this module is to be a *good neighbour* on a shared host (a Windows
Terminal Server / RDS where many users run the app at once): fill idle cores for a
lone user, but yield instantly the moment anyone else needs the CPU.

Three levers, all here and all individually testable (the OS calls are injected /
guarded so the logic runs on any platform):

* ``worker_count`` — a bounded, session-aware pool size. Caps lower in an RDP
  session so one user can't grab the whole box; overridable via ``BELEG_WORKERS``.
* ``set_current_thread_below_normal`` — drop a worker thread's priority so the OS
  preempts it for any interactive work (including other sessions' work).
* ``SystemCpuSampler`` — a delta-based whole-system CPU reading (``GetSystemTimes``,
  no extra dependency) so background prefetch backs off when the box is loaded.

Nothing here imports the model, the UI, or the render service.
"""

from __future__ import annotations

import os
import sys
import logging
import threading
from typing import Callable, Mapping, Optional

logger = logging.getLogger("belegtool_compress")

IS_WINDOWS = sys.platform == "win32"

# Windows constants
_SM_REMOTESESSION = 0x1000
_THREAD_PRIORITY_BELOW_NORMAL = -1

# pool caps — a console (local) session may use more cores than an RDP session,
# where we deliberately stay small so N concurrent users don't oversubscribe.
CAP_LOCAL = 4
CAP_REMOTE = 2


def is_remote_session(*, _force: Optional[bool] = None) -> bool:
    """True when the app runs inside an RDP / Terminal-Server session.

    ``_force`` is a test seam. Falls back to the ``SESSIONNAME`` env convention
    (``RDP-Tcp#…``) if the Win32 call is unavailable.
    """
    if _force is not None:
        return _force
    if IS_WINDOWS:
        try:
            import ctypes
            return bool(ctypes.windll.user32.GetSystemMetrics(_SM_REMOTESESSION))
        except Exception:
            pass
    return os.environ.get("SESSIONNAME", "").upper().startswith("RDP-")


_WARNED_OVERRIDES: set = set()
_MAX_WARNED = 16               # bound the once-per-value warning cache (a hostile env cannot grow it)
MAX_WORKERS_OVERRIDE = 64      # BELEG_WORKERS above this is clamped (each worker holds its own pdf session)


def _warn_once(key: str, msg: str, *args) -> None:
    if key not in _WARNED_OVERRIDES and len(_WARNED_OVERRIDES) < _MAX_WARNED:
        _WARNED_OVERRIDES.add(key)
        logger.warning(msg, *args)


def worker_count(
    *,
    env: Optional[Mapping[str, str]] = None,
    cpu_count: Optional[int] = None,
    remote: Optional[bool] = None,
) -> int:
    """Number of background worker threads to use.

    ``BELEG_WORKERS`` (a positive int) overrides everything. Otherwise:
    ``clamp(1, cores - 1, cap)`` where the cap is smaller in an RDP session.
    Always at least 1 (so a single-core box still makes progress). The override is clamped to
    ``MAX_WORKERS_OVERRIDE``. Note: the compression pool is sized ONCE, by the first call.
    """
    if env is None:
        env = os.environ   # resolved per call (a default of os.environ would print the whole environment in help())
    override = env.get("BELEG_WORKERS", "").strip()
    if override:
        if override.isascii() and override.isdigit():
            try:
                n = int(override)
                if n >= 1:
                    if n > MAX_WORKERS_OVERRIDE:
                        _warn_once("clamp:" + override[:32], "BELEG_WORKERS=%s auf %d begrenzt",
                                   override[:32], MAX_WORKERS_OVERRIDE)
                        n = MAX_WORKERS_OVERRIDE
                    return n
            except ValueError:  # over-long digit strings (int() digit limit)
                pass
        _warn_once(override[:64], "BELEG_WORKERS=%r ignoriert (erwartet: positive ganze Zahl)", override[:64])
    cores = cpu_count if cpu_count is not None else (os.cpu_count() or 2)
    cap = CAP_REMOTE if (is_remote_session() if remote is None else remote) else CAP_LOCAL
    return max(1, min(cap, cores - 1))


_tls = threading.local()


def is_background_thread() -> bool:
    """True for a thread that ran :func:`set_current_thread_below_normal` (a pool worker for background
    work). The rasterizer's process-wide lock gives such threads lower priority than interactive ones."""
    return bool(getattr(_tls, "background", False))


def set_current_thread_below_normal() -> None:
    """Mark the calling thread as background work and lower its priority so the OS preempts it for
    interactive work. The OS part is a no-op (and never raises) off Windows or if the call fails — used as a
    ``ThreadPoolExecutor(initializer=…)``."""
    _tls.background = True
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        # Declare the signatures: undeclared, the 64-bit pseudo-handle is truncated to a C int and the call fails.
        k32.GetCurrentThread.argtypes = []
        k32.GetCurrentThread.restype = wintypes.HANDLE
        k32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
        k32.SetThreadPriority.restype = wintypes.BOOL
        handle = k32.GetCurrentThread()  # pseudo-handle, no close
        k32.SetThreadPriority(handle, _THREAD_PRIORITY_BELOW_NORMAL)
    except Exception:
        pass


def _filetime(ft) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


class SystemCpuSampler:
    """Whole-system CPU busy fraction (0..1) over the interval between calls.

    Delta-based against ``GetSystemTimes`` (kernel time *includes* idle, so
    busy = (kernel + user) - idle). The first call has no baseline → returns 0.0.
    Thread-safe; the reader is injected so tests can drive it deterministically.
    """

    def __init__(self, reader: Optional[Callable[[], Optional[tuple]]] = None):
        self._reader = reader or self._read_system_times
        self._prev: Optional[tuple] = None
        self._last = 0.0
        self._lock = threading.Lock()

    @staticmethod
    def _read_system_times() -> Optional[tuple]:
        if not IS_WINDOWS:
            return None
        try:
            import ctypes
            from ctypes import wintypes
            idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
            ok = ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
            if not ok:
                return None
            return _filetime(idle), _filetime(kernel), _filetime(user)
        except Exception:
            return None

    def load(self) -> float:
        with self._lock:  # read + delta under one lock: samples cannot be stored out of order
            sample = self._reader()
            if sample is None:
                return 0.0  # unknown → assume idle (don't throttle blindly)
            idle_t, kernel_t, user_t = sample
            prev = self._prev
            if prev is None:
                self._prev = sample
                return 0.0
            d_idle = idle_t - prev[0]
            d_total = (kernel_t - prev[1]) + (user_t - prev[2])  # kernel already counts idle
            if d_total <= 0:  # the counters have not advanced (coarse ~15 ms tick) or went backwards:
                if d_total < 0:  # keep the baseline for a stalled counter, restart it after a backwards jump
                    self._prev = sample
                return self._last
            self._prev = sample
            busy = d_total - d_idle
            self._last = max(0.0, min(1.0, busy / d_total))
            return self._last


# process-wide default sampler (the render service uses this unless injected)
default_sampler = SystemCpuSampler()


def _reset_sampler_after_fork() -> None:
    """Child side of ``os.fork()`` only: the sampler lock may have been held by a thread that does not exist here."""
    try:
        default_sampler._lock = threading.Lock()
    except Exception:  # pragma: no cover
        pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_sampler_after_fork)


# --- render-cache budget sizing -------------------------------------------- #
# The render cache budget defaults to a fraction of installed RAM (clamped),
# instead of a fixed 200 MiB, so it scales with the machine. The user can still
# grow/shrink it with the ＋/－ controls (CoreApi.set_render_budget).
_CACHE_RAM_FRACTION = 1 / 32          # ~3% of RAM
_CACHE_BUDGET_FLOOR = 128 * 1024 * 1024   # never below 128 MiB
_CACHE_BUDGET_CEIL = 1024 * 1024 * 1024   # never above 1 GiB by default


def default_budget_for_ram(total_bytes: int) -> int:
    """Render-cache budget (bytes) for a machine with ``total_bytes`` of RAM.

    Pure + injectable so it's unit-testable. Examples (fraction 1/32, clamped):
    4 GB→128 MiB (floor), 8 GB→256 MiB, 16 GB→512 MiB, 32 GB→1 GiB (ceil).
    Unknown/zero RAM falls back to the floor.
    """
    if total_bytes <= 0:
        return _CACHE_BUDGET_FLOOR
    return max(_CACHE_BUDGET_FLOOR, min(_CACHE_BUDGET_CEIL, int(total_bytes * _CACHE_RAM_FRACTION)))


def _memstatus():
    """``MEMORYSTATUSEX`` filled by ``GlobalMemoryStatusEx`` (Windows), else ``None``."""
    try:
        import ctypes
        from ctypes import wintypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return stat
    except Exception:
        pass
    return None


def total_physical_ram() -> int:
    """Installed physical RAM in bytes (Windows ``GlobalMemoryStatusEx``); 0 on failure."""
    stat = _memstatus()
    return int(stat.ullTotalPhys) if stat is not None else 0


def _meminfo_available(path: str = "/proc/meminfo") -> int:
    """``MemAvailable`` of a Linux ``/proc/meminfo``-style file in bytes; 0 if missing/unparsable."""
    try:
        with open(path, "r", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except Exception:
        pass
    return 0


def available_ram() -> int:
    """Currently available physical RAM in bytes (Windows ``GlobalMemoryStatusEx``, Linux
    ``/proc/meminfo``); 0 = unknown (callers then apply no RAM cap)."""
    if IS_WINDOWS:
        stat = _memstatus()
        return int(stat.ullAvailPhys) if stat is not None else 0
    if sys.platform.startswith("linux"):
        return _meminfo_available()
    return 0


def workers_for_ram(workers: int, bytes_per_worker: int, avail: Optional[int] = None) -> int:
    """Lower ``workers`` so that, together, they use at most HALF of the available RAM (other sessions /
    users need some too). ``avail`` 0/unknown or no per-worker cost -> unchanged; never below 1."""
    if avail is None:
        avail = available_ram()
    if avail <= 0 or bytes_per_worker <= 0:
        return workers
    return max(1, min(workers, (avail // 2) // bytes_per_worker))
