# Handover to the Windows PC

State (2026-12-20): `v0.2.0` (`bb75deb`) is released; DigitalerUnterlagenOrdner's `requirements.txt` pins that commit.

## Owner decisions of 2026-11-29 (recorded on `docs/windows-handover`)
- PR #1 is the base: done (merged, then #2-#7). Python >=3.12: done (`pyproject.toml`, CI 3.12-3.14).
- "Port the `main`-only items, each with its test": **only partly in `v0.2.0`.**
  - Missing: `max_pages` / `PageLimitExceeded` (no page limit at all), explicit `user_units` (a small cache is used instead).
  - Thread priority signatures were lost, so pool threads were not lowered on Windows (`v0.1.0` and `v0.2.0`).
    Fixed after `v0.2.0` with a real-Win32 test (`tests/test_windows_real.py`); not released yet.
  - The other `ctypes` calls pass no handles and work without declared signatures.

## Still open
- Owner: port `max_pages` or drop it; when to release the thread priority fix and bump the pin.
- No `test` branch, no `CLAUDE.md`, no `manual_tests/`.
- Not verified: RDP detection in a real remote session, a real-world scanned PDF.

## Set up
```
git clone https://github.com/tobiasheinrichfaska/belegtool-compress.git
cd belegtool-compress
py -3.13 -m venv .venv && .venv\Scripts\activate
pip install -e .[dev]
pytest -q
```
Also run once with `py -3.12` (lowest supported Python; CI covers it).

## To verify on Windows (could NOT be run on Linux)
1. `cpu.py` ctypes paths: `set_current_thread_below_normal`, `SystemCpuSampler` (GetSystemTimes), `total_physical_ram`, RDP detection. Smoke check:
   ```
   python -c "from belegtool_compress import cpu; print(cpu.worker_count(), cpu.is_remote_session(), cpu.total_physical_ram()); s=cpu.SystemCpuSampler(); import time; s.load(); time.sleep(1); print(s.load())"
   ```
   Task Manager: worker threads of a large compression run at below-normal priority.
2. A real 50+ page PDF (pool path) while foreground raster work is active: no hang, background work resumes.
3. Memory: a 120-page A4 300 dpi scan peaked at ~300 MB RSS on Linux; compare.

## Open decisions (owner)
- `LICENSE` and README point to `LICENSE_COMMERCIAL.md`, which lives in the main DigitalerUnterlagenOrdner repo, not here (the reference ships in the sdist and wheel).
- The Windows checks above were run on 2026-11-29 on the states before the merge (see `docs/windows-handover`).
- `pyproject.toml` has no `authors`/`maintainers`.

## Decisions taken (keep unless you disagree)
- `compress_all_methods(config=None)` means `DEFAULT_CONFIG`.
- An absurd `/UserUnit` (beyond the box bound) is ignored; the per-page unit list is dropped when pikepdf and pdfium disagree on the page count.
- Foreground priority is held per rasterizer call, not per open session (R13, PR #6).
- Without PyMuPDF the tests that need `fitz` are skipped; `pip install -e .[dev]` runs everything.

## Known, accepted
- No total-work/time cap (README "Limits"); callers use `cancel` or their own timeout.
- `UserUnit` cache keeps the last 4 inputs alive by design.
- Non-multiple-of-90 `/Rotate` values are outside the PDF spec.

## How the audit rounds were run
Small read-only audit agents per module (or per angle: README vs behavior, packaging, API fuzzing), then an independent refutation pass, then fixes with a test that fails without the fix. Only confirmed findings were fixed.
