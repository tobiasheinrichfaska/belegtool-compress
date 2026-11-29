# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Regression tests for the Windows ctypes signatures and SystemCpuSampler counter-reset handling.

Everything here runs off Windows: ``ctypes.windll`` is replaced by a fake object and
``cpu.IS_WINDOWS`` is forced on for the duration of a test.
"""

import ctypes
import threading
from ctypes import wintypes
from types import SimpleNamespace

import pytest

from belegtool_compress import cpu
from belegtool_compress.cpu import SystemCpuSampler


# --- fake Win32 surface ----------------------------------------------------- #

def _fake_windll(*, pseudo_handle=-2, get_thread_raises=False):
    calls = SimpleNamespace(priority=[])

    def get_current_thread():
        if get_thread_raises:
            raise OSError("boom")
        return pseudo_handle

    def set_thread_priority(handle, prio):
        calls.priority.append((handle, prio))
        return 1

    def get_system_times(idle, kernel, user):
        return 0  # failure → reader must return None

    def global_memory_status_ex(_stat):
        return 0  # failure → total_physical_ram must return 0

    k32 = SimpleNamespace(
        GetCurrentThread=get_current_thread,
        SetThreadPriority=set_thread_priority,
        GetSystemTimes=get_system_times,
        GlobalMemoryStatusEx=global_memory_status_ex,
    )
    user32 = SimpleNamespace(GetSystemMetrics=lambda _i: 0)
    return SimpleNamespace(kernel32=k32, user32=user32, calls=calls)


@pytest.fixture
def fake_windows(monkeypatch):
    fake = _fake_windll()
    monkeypatch.setattr(cpu, "IS_WINDOWS", True)
    monkeypatch.setattr(ctypes, "windll", fake, raising=False)
    return fake


def _run_in_thread(fn):
    # set_current_thread_below_normal mutates thread-local state; keep it off the test thread.
    err = []

    def target():
        try:
            fn()
        except BaseException as e:  # pragma: no cover - surfaced below
            err.append(e)

    t = threading.Thread(target=target)
    t.start()
    t.join()
    if err:
        raise err[0]


# --- ctypes signatures ------------------------------------------------------ #

def test_set_thread_priority_declares_handle_argtypes_and_bool_restype(fake_windows):
    _run_in_thread(cpu.set_current_thread_below_normal)
    k32 = fake_windows.kernel32
    # GetCurrentThread returns a HANDLE (pointer-sized); must not be truncated to int.
    assert k32.GetCurrentThread.restype is wintypes.HANDLE
    assert k32.GetCurrentThread.argtypes == []
    assert k32.SetThreadPriority.argtypes == [wintypes.HANDLE, ctypes.c_int]
    assert k32.SetThreadPriority.restype is wintypes.BOOL


def test_set_thread_priority_passes_pseudo_handle_and_below_normal(fake_windows):
    _run_in_thread(cpu.set_current_thread_below_normal)
    assert fake_windows.calls.priority == [(-2, cpu._THREAD_PRIORITY_BELOW_NORMAL)]


def test_set_thread_priority_failure_is_swallowed(monkeypatch):
    fake = _fake_windll(get_thread_raises=True)
    monkeypatch.setattr(cpu, "IS_WINDOWS", True)
    monkeypatch.setattr(ctypes, "windll", fake, raising=False)
    _run_in_thread(cpu.set_current_thread_below_normal)  # must not raise


def test_non_windows_never_touches_windll(monkeypatch):
    touched = []

    class Probe:
        def __getattr__(self, name):
            touched.append(name)
            raise AssertionError(f"windll accessed off Windows: {name}")

    monkeypatch.setattr(cpu, "IS_WINDOWS", False)
    monkeypatch.setattr(ctypes, "windll", Probe(), raising=False)
    _run_in_thread(cpu.set_current_thread_below_normal)
    assert SystemCpuSampler()._reader() is None
    assert cpu.total_physical_ram() == 0
    cpu.is_remote_session(_force=None)
    assert touched == []


def test_get_system_times_declares_pointer_argtypes_and_bool_restype(fake_windows):
    assert SystemCpuSampler._read_system_times() is None  # fake reports failure
    k32 = fake_windows.kernel32
    ft_p = ctypes.POINTER(wintypes.FILETIME)
    # The fake was replaced by a plain function, so the declarations land on it.
    assert k32.GetSystemTimes.argtypes == [ft_p, ft_p, ft_p]
    assert k32.GetSystemTimes.restype is wintypes.BOOL


def test_global_memory_status_ex_declares_struct_pointer_argtypes(fake_windows):
    assert cpu.total_physical_ram() == 0  # fake reports failure
    argtypes = fake_windows.kernel32.GlobalMemoryStatusEx.argtypes
    assert len(argtypes) == 1
    assert argtypes[0].__name__ == "LP_MEMORYSTATUSEX"
    assert fake_windows.kernel32.GlobalMemoryStatusEx.restype is wintypes.BOOL


def test_get_system_metrics_declares_int_signature(fake_windows):
    cpu.is_remote_session(_force=None)
    fn = fake_windows.user32.GetSystemMetrics
    assert fn.argtypes == [ctypes.c_int]
    assert fn.restype is ctypes.c_int


# --- SystemCpuSampler counter resets ---------------------------------------- #

def _sampler(samples):
    it = iter(samples)
    return SystemCpuSampler(reader=lambda: next(it))


def test_backwards_idle_counter_does_not_report_full_busy():
    # idle goes 100 -> 150 (normal, 2/3 busy), then 150 -> 10 (reset). Pre-fix this read 1.0.
    s = _sampler([(100, 200, 100), (150, 300, 150), (10, 400, 200)])
    assert s.load() == 0.0          # first call: no baseline
    first = s.load()
    assert first == pytest.approx(100 / 150)
    assert s.load() == pytest.approx(first)  # invalid interval → previous value, not 1.0


def test_backwards_counter_with_no_previous_value_returns_zero():
    s = _sampler([(100, 200, 100), (10, 400, 200)])
    assert s.load() == 0.0
    assert s.load() == 0.0


def test_backwards_kernel_counter_is_invalid_too():
    s = _sampler([(100, 200, 100), (150, 300, 150), (160, 250, 160)])
    s.load()
    good = s.load()
    assert good == pytest.approx(100 / 150)
    assert s.load() == pytest.approx(good)


def test_backwards_sample_becomes_new_baseline():
    s = _sampler([
        (100, 200, 100),   # baseline
        (150, 300, 150),   # valid: busy 100/150
        (10, 400, 200),    # reset: invalid, becomes baseline
        (60, 450, 250),    # valid vs. the reset sample: d_idle=50, d_total=100 → busy 0.5
    ])
    s.load()
    s.load()
    s.load()
    assert s.load() == pytest.approx(0.5)
    assert s._prev == (60, 450, 250)
