# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Real Win32 calls (no fake ``ctypes.windll``): the fakes cannot see a missing ``argtypes``/``restype``."""

import ctypes
import sys
import threading

import pytest

from belegtool_compress import cpu


@pytest.mark.skipif(sys.platform != "win32", reason="needs the real Win32 API")
def test_background_thread_really_runs_below_normal():
    k32 = ctypes.WinDLL("kernel32")  # own instance: signatures set elsewhere must not help the code under test
    k32.GetCurrentThread.restype = ctypes.c_void_p
    k32.GetThreadPriority.argtypes = [ctypes.c_void_p]
    seen = []

    def work():
        cpu.set_current_thread_below_normal()
        seen.append(k32.GetThreadPriority(k32.GetCurrentThread()))

    thread = threading.Thread(target=work)
    thread.start()
    thread.join(timeout=10)
    assert seen == [-1]
