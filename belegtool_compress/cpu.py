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


def worker_count(
    *,
    env: Mapping[str, str] = os.environ,
    cpu_count: Optional[int] = None,
    remote: Optional[bool] = None,
) -> int:
    """Number of background worker threads to use.

    ``BELEG_WORKERS`` (a positive int) overrides everything. Otherwise:
    ``clamp(1, cores - 1, cap)`` where the cap is smaller in an RDP session.
    Always at least 1 (so a single-core box still makes progress).
    """
    override = env.get("BELEG_WORKERS", "").strip()
    if override:
        if override.isascii() and override.isdigit():
            try:
                if int(override) >= 1:
                    return int(override)
            except ValueError:  # pragma: no cover - defensive
                pass
        if override not in _WARNED_OVERRIDES:  # once per process, not on every call
            _WARNED_OVERRIDES.add(override)
            logger.warning("BELEG_WORKERS=%r ignoriert (erwartet: positive ganze Zahl)", override)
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
        handle = ctypes.windll.kernel32.GetCurrentThread()  # pseudo-handle, no close
        ctypes.windll.kernel32.SetThreadPriority(handle, _THREAD_PRIORITY_BELOW_NORMAL)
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
        sample = self._reader()
        if sample is None:
            return 0.0  # unknown → assume idle (don't throttle blindly)
        idle_t, kernel_t, user_t = sample
        with self._lock:
            prev = self._prev
            self._prev = sample
        if prev is None:
            return 0.0
        d_idle = idle_t - prev[0]
        d_total = (kernel_t - prev[1]) + (user_t - prev[2])  # kernel already counts idle
        if d_total <= 0:
            return 0.0
        busy = d_total - d_idle
        return max(0.0, min(1.0, busy / d_total))


# process-wide default sampler (the render service uses this unless injected)
default_sampler = SystemCpuSampler()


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


def total_physical_ram() -> int:
    """Installed physical RAM in bytes (Windows ``GlobalMemoryStatusEx``); 0 on failure."""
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
            return int(stat.ullTotalPhys)
    except Exception:
        pass
    return 0
