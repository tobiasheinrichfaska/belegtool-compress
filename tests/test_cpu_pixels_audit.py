# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Regression tests for audit fixes in cpu.py and pixels.py."""

import math
import threading

import pytest

from belegtool_compress.cpu import SystemCpuSampler, worker_count
from belegtool_compress.pixels import capped_dpi_for_size


def test_worker_count_ignores_superscript_digit_override():
    # "²".isdigit() is True but int("²") raises; must fall back instead of crashing.
    assert worker_count(env={"BELEG_WORKERS": "²"}, cpu_count=6, remote=False) == 4


def test_sampler_stores_baselines_in_read_order_under_concurrency():
    # Deterministic interleaving: thread A is parked inside the reader (for at most 0.5 s) until
    # thread B also reaches it. Reads happen in order A, B. If the read were not serialised with
    # the store (pre-fix), B would store its later sample first and A would overwrite it with the
    # earlier one, so _prev would not match the last read.
    a_sample, b_sample = (0, 0, 0), (10, 100, 0)
    reads = []
    a_in_reader = threading.Event()
    b_in_reader = threading.Event()

    def reader():
        if not reads:
            reads.append(a_sample)
            a_in_reader.set()
            b_in_reader.wait(0.5)  # on fixed code B is blocked on the lock, so this times out
            return a_sample
        reads.append(b_sample)
        b_in_reader.set()
        return b_sample

    s = SystemCpuSampler(reader=reader)
    ta = threading.Thread(target=s.load)
    tb = threading.Thread(target=s.load)
    ta.start()
    assert a_in_reader.wait(2)
    tb.start()
    ta.join()
    tb.join()
    # The stored baseline must be the last sample read, never an earlier one.
    assert reads == [a_sample, b_sample]
    assert s._prev == reads[-1]


@pytest.mark.parametrize("w, h", [
    (math.nan, 100.0), (100.0, math.nan), (math.inf, 100.0), (100.0, -math.inf),
])
def test_capped_dpi_non_finite_size_returns_dpi_unchanged(w, h):
    assert capped_dpi_for_size(w, h, 300) == 300
