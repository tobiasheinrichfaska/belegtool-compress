# Handover to Claude Code on the web (2026-11-29)

The Windows-only checks are done. This file replaces the earlier "Handover to the Windows PC".

## Read first: two diverged lines
Both start at `ca81589` (same code as tag `v0.1.0` apart from docs).

| | `main` (`7c4df31`) | PR #1 `fix/failed-method-is-not-no-gain` (`5fdaa97`) |
|---|---|---|
| Commits since `ca81589` | 10 (audit rounds 1-8) | 36 (audit rounds 1-12, round 13 open) |
| `version` / `requires-python` | 0.1.0 / >=3.10 | 0.2.0 / >=3.12 |
| Only here (examples) | `max_pages` + `PageLimitExceeded`, deferred pdfium close, no pool wait while the caller holds a foreground session, explicit `user_units`, ctypes signatures for the thread priority | `strict` + `CompressionFailed`, `CandidateSet.errors`, input/config validation, RAM-limited workers, fork safety, physical page size kept, floors + sdist CI jobs |
| Thread priority on Windows | works | **broken** (below) |

* PR #1 is `CONFLICTING`: `ci.yml`, `README.md`, six package modules and several test files.
  GitHub does not run `pull_request` workflows while a PR conflicts, so further pushes there get no CI until resolved.
  Its "CI 8/8 green" is from before `main` moved.
* Reconcile the two before any further audit round. "Main-only" fixes are not covered by the PR's audits and vice versa.
  PR #1 documents "foreground session + waiting for background work on the same thread" as a caller contract (R2-4);
  `main` changed code for it. Not re-tested on the PC.
* There is no `test` branch yet. The owner's rule for code repos is: work branch -> `test` -> `main`,
  with `test` -> `main` only on the owner's instruction. Create `test` from `main` and add it to the CI triggers.

## Decided by the owner (2026-11-29)
1. **PR #1 is the base.** Port the `main`-only items onto it, each with its test.
2. **Python floor: >=3.12.**

Still open, ask the owner: when to tag `v0.2.0` and bump the pin in DigitalerUnterlagenOrdner.
Nothing goes into `main` without the owner's instruction.

## Bug found on Windows: background threads are not lowered in priority
Affects PR #1 **and the released tag `v0.1.0`** (pinned by DigitalerUnterlagenOrdner). Not `main`.

Cause: `cpu.set_current_thread_below_normal` calls `GetCurrentThread` / `SetThreadPriority` without
`argtypes`/`restype`; the 64-bit pseudo-handle is truncated and the call fails silently. A pool thread reported
priority 0 instead of -1. The fake-`ctypes.windll` tests cannot see this.

Fix (as on `main`):
```python
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        # Declare the signatures so the 64-bit handle is not truncated to a C int.
        k32.GetCurrentThread.argtypes = []
        k32.GetCurrentThread.restype = wintypes.HANDLE
        k32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
        k32.SetThreadPriority.restype = wintypes.BOOL
        handle = k32.GetCurrentThread()  # pseudo-handle, no close
        k32.SetThreadPriority(handle, _THREAD_PRIORITY_BELOW_NORMAL)
```
Regression test to add as `tests/test_windows_real.py` (runs in the Windows CI jobs; add the SPDX header).
On PR #1 it was red before the fix and green after; full suite with fix: 503 passed, 6 skipped.
```python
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
```
`main` has the fix; check that it also has a real (not faked) test like this one.

## Windows results (Windows 11, 8 logical CPUs, 8 GB RAM, local console session)
Test suites:

| State | Python | Command | Result |
|---|---|---|---|
| `main` `7c4df31` | 3.13 | `pytest` | 222 passed, 12 warnings (Pillow `getdata` deprecation), exit 0 |
| PR `5fdaa97` | 3.13 | `-X dev -W error -W error::ResourceWarning` | 502 passed, 6 skipped (`os.fork`), exit 0 |
| PR `5fdaa97` | 3.12 | same | 502 passed, 6 skipped, exit 0 |

Real Win32 calls (both states unless noted):

| Check | Result |
|---|---|
| `total_physical_ram` | equals the value Windows reports |
| `available_ram` (PR only) | plausible |
| `SystemCpuSampler` | about 0.4 with normal load, 1.000 with all cores busy |
| `is_remote_session` / `worker_count` | False / 4 (console session) |
| Pool thread priority | `main`: -1; PR: **0**; PR with fix: -1 |

80-page scan (pool path) with a foreground session open for 6 s in another thread:

| | `main` | PR |
|---|---|---|
| Foreground renders, median / max | 32 / 46 ms | 30 / 63 ms |
| Background progress during the session | 0 `cancel` calls | 1 call, none after 2 s |
| After closing | resumed and finished, no hang | resumed and finished, no hang |

120-page A4 300 dpi synthetic grayscale scan (75 MiB), `compress_all_methods`, fresh process:

| | `main` | PR |
|---|---|---|
| Peak working set (before -> after) | 109 -> 743 MiB | 110 -> 711 MiB |
| Duration | 39 s | 46 s |

This is more than the ~300 MB RSS measured on Linux. The inputs are not identical, so it is not a like-for-like
comparison; if the number matters, measure both platforms with the same generated file. Single runs, no benchmark.

## Not verified
* Python 3.10 (not installed on the PC; no longer needed with the >=3.12 floor). Python 3.14 was not run on the PC.
* RDP / Terminal Server detection inside a real remote session.
* A real-world scanned PDF: only synthetic documents were used.
* Floors and sdist jobs were not repeated on Windows.

## Also open
* No `CLAUDE.md` and no `manual_tests/` in this repo (both required by the owner's project conventions).
* Decisions recorded on `main` (keep unless you disagree): `max_pages` default 500, no global cache pinning input
  PDFs, background work is deliberately starved during a foreground session, tests needing `fitz` are skipped
  without PyMuPDF. No page-time cap; `pixels.capped_dpi(page)` has no caller in this repo.
