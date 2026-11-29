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
    readings = iter([(0, 0, 0), (10, 100, 0), (20, 200, 0)])
    gate = threading.Lock()

    def reader():
        with gate:
            return next(readings)

    s = SystemCpuSampler(reader=reader)
    threads = [threading.Thread(target=s.load) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # The stored baseline must be the last sample read, never an earlier one.
    assert s._prev == (20, 200, 0)


@pytest.mark.parametrize("w, h", [
    (math.nan, 100.0), (100.0, math.nan), (math.inf, 100.0), (100.0, -math.inf),
])
def test_capped_dpi_non_finite_size_returns_dpi_unchanged(w, h):
    assert capped_dpi_for_size(w, h, 300) == 300
